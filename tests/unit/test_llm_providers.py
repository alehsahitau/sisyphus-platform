"""Пользовательские LLM-провайдеры: URL, совместимость и выбор модели."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.llm.dto import (
    AddUserLLMProviderCommand,
    DeleteUserLLMProviderCommand,
    SetUserLLMProviderEnabledCommand,
)
from src.application.llm.service import UserLLMProviderPolicy, UserLLMProviderService
from src.application.shared.dto import SelectionRequest
from src.domain.llm_provider import validate_user_base_url
from tests.support.storage import InMemoryUserLLMProviderRepository

if TYPE_CHECKING:
    from src.application.identity.ports import AgentSpecView

_NOW = datetime(2026, 11, 6, tzinfo=UTC)


class _Registry:
    """Минимальный реестр для резолвера выбора."""

    default_agent = 'assistant'

    def names(self) -> tuple[str, ...]:
        return ('assistant',)

    def check_access(self, name: str | None, *, user_role: str | None = None) -> AgentSpecView:
        del name, user_role

        class _Spec:
            name: str = 'assistant'
            provider: str | None = None

        return _Spec()


def _service() -> UserLLMProviderService:
    return UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True, max_providers_per_user=2),
        clock=lambda: _NOW,
        id_factory=lambda: 'opencode',
    )


def _command(**overrides: object) -> AddUserLLMProviderCommand:
    data: dict[str, Any] = {
        'user_id': 'u1',
        'label': 'OpenCode Zen',
        'base_url': 'https://opencode.ai/zen/v1',
        'compatibility': 'openai_chat',
        'default_model': 'glm-5.3',
        'models': ('deepseek-v4.1-flash', 'kimi-k3'),
    }
    data.update(overrides)
    return AddUserLLMProviderCommand(**data)


async def test_add_provider_and_ownership() -> None:
    service = _service()
    view = await service.add(_command())
    assert view.provider_id == 'opencode'
    assert view.models == ('glm-5.3', 'deepseek-v4.1-flash', 'kimi-k3')
    assert await service.get_owned(user_id='u2', provider_id='opencode') is None
    await service.delete(DeleteUserLLMProviderCommand(user_id='u1', provider_id='opencode'))
    assert await service.list_providers(user_id='u1') == []


async def test_provider_changes_invalidate_runtime_cache() -> None:
    """Добавление, переключение и удаление провайдера сбрасывают графы."""
    invalidated: list[str] = []
    service = UserLLMProviderService(
        repository=InMemoryUserLLMProviderRepository(),
        policy=UserLLMProviderPolicy(enabled=True, max_providers_per_user=2),
        clock=lambda: _NOW,
        id_factory=lambda: 'opencode',
        invalidate=invalidated.append,
    )

    await service.add(_command())
    await service.set_enabled(SetUserLLMProviderEnabledCommand(user_id='u1', provider_id='opencode', enabled=False))
    await service.delete(DeleteUserLLMProviderCommand(user_id='u1', provider_id='opencode'))

    assert invalidated == ['u1', 'u1', 'u1']


async def test_delete_foreign_provider_is_not_found() -> None:
    service = _service()
    await service.add(_command())
    with pytest.raises(NotFoundError):
        await service.delete(DeleteUserLLMProviderCommand(user_id='u2', provider_id='opencode'))


async def test_private_url_requires_flag() -> None:
    with pytest.raises(ValueError, match='приватные'):
        validate_user_base_url('http://127.0.0.1:11434/v1')
    assert validate_user_base_url('http://127.0.0.1:11434/v1', allow_private=True)


async def test_unknown_compatibility_rejected() -> None:
    service = _service()
    with pytest.raises(InvalidCommandError):
        await service.add(_command(compatibility='magic'))


def test_resolver_parses_provider_and_model() -> None:
    resolver = ResolveAgentSelectionUseCase(
        registry=_Registry(),
        default_models={'ollama': 'qwen3:8b'},
    )
    result = resolver.execute(SelectionRequest(modes={'model': 'opencode:glm-5.3'}))
    assert result.provider == 'opencode'
    assert result.model == 'glm-5.3'


def test_resolver_requires_model_for_user_provider() -> None:
    resolver = ResolveAgentSelectionUseCase(registry=_Registry())
    with pytest.raises(ValueError, match='модель'):
        resolver.execute(SelectionRequest(modes={'model': 'opencode'}))


def test_resolver_uses_default_model_for_builtin() -> None:
    resolver = ResolveAgentSelectionUseCase(
        registry=_Registry(),
        default_models={'ollama': 'qwen3:8b'},
    )
    result = resolver.execute(SelectionRequest(modes={'model': 'ollama'}))
    assert result.provider == 'ollama'
    assert result.model == 'qwen3:8b'


@pytest.mark.parametrize('raw_level', ['none', 'minimal', 'medium', 'xhigh', 'max', ' High '])
def test_resolver_accepts_normalized_reasoning_levels(raw_level: str) -> None:
    """Приём выбора принимает общие уровни reasoning и нормализует регистр."""
    resolver = ResolveAgentSelectionUseCase(registry=_Registry())

    result = resolver.execute(SelectionRequest(modes={'model': 'ollama:qwen3:8b', 'reasoning': raw_level}))

    assert result.reasoning_effort == raw_level.strip().lower()


def test_resolver_rejects_unknown_reasoning_level() -> None:
    """Неизвестное значение reasoning отклоняется, а не сводится молча."""
    resolver = ResolveAgentSelectionUseCase(registry=_Registry())

    with pytest.raises(ValueError, match='Недопустимый режим reasoning'):
        resolver.execute(SelectionRequest(modes={'model': 'ollama:qwen3:8b', 'reasoning': 'maximum'}))
