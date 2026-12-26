"""Выбор модели/effort: auto/best, baseline и requested-контракт."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import pytest

from src.application.identity.selection import ResolveAgentSelectionUseCase
from src.application.shared.dto import SelectionRequest

if TYPE_CHECKING:
    from src.application.identity.ports import AgentSpecView


@dataclass
class _Spec:
    name: str = 'assistant'
    provider: str | None = None


class _Registry:
    """Минимальный реестр с записью проверки ACL."""

    default_agent = 'assistant'

    def __init__(self, provider: str | None = None) -> None:
        self._provider = provider
        self.checked: list[tuple[str | None, str | None]] = []

    def names(self) -> tuple[str, ...]:
        return ('assistant',)

    def check_access(self, name: str | None, *, user_role: str | None = None) -> AgentSpecView:
        self.checked.append((name, user_role))
        return _Spec(provider=self._provider)


@pytest.mark.parametrize('raw', ['auto', ' AUTO ', 'best', 'Best'])
def test_auto_and_best_resolve_baseline_and_requested_auto(raw: str) -> None:
    """`auto`/`best` не попадают в resolved model, а дают baseline и requested=auto."""
    registry = _Registry()
    resolver = ResolveAgentSelectionUseCase(
        registry=registry,
        default_provider='ollama',
        default_models={'ollama': 'qwen3:8b'},
    )

    result = resolver.execute(SelectionRequest(modes={'model': raw}, user_role='viewer'))

    assert result.provider == 'ollama'
    assert result.model == 'qwen3:8b'
    assert result.requested_model == 'auto'
    assert result.requested_reasoning == 'auto'
    assert result.reasoning_effort == 'auto'
    assert registry.checked == [('assistant', 'viewer')]


def test_auto_normalizes_qwen3_provider_and_uses_spec_provider() -> None:
    """Baseline для auto берёт провайдера спеки (qwen3→ollama) и его модель."""
    registry = _Registry(provider='qwen3')
    resolver = ResolveAgentSelectionUseCase(registry=registry, default_models={'ollama': 'qwen3:8b'})

    result = resolver.execute(SelectionRequest(modes={'model': 'auto'}))

    assert result.provider == 'ollama'
    assert result.model == 'qwen3:8b'
    assert result.requested_model == 'auto'

    explicit_spec = ResolveAgentSelectionUseCase(
        registry=_Registry(provider='mistral'),
        default_models={'mistral': 'magistral-small'},
    ).execute(SelectionRequest(modes={'model': 'best', 'reasoning': ' High '}))
    assert explicit_spec.provider == 'mistral'
    assert explicit_spec.model == 'magistral-small'
    assert explicit_spec.requested_model == 'auto'
    assert explicit_spec.requested_reasoning == 'high'


def test_explicit_model_and_reasoning_are_stored_as_requested() -> None:
    """Обычный выбор хранит resolved-модель и нормализованный reasoning в requested."""
    registry = _Registry()
    resolver = ResolveAgentSelectionUseCase(
        registry=registry,
        allowed_providers=('ollama', 'openai'),
        default_models={'ollama': 'qwen3:8b'},
        allow_user_providers=True,
    )

    explicit = resolver.execute(SelectionRequest(modes={'model': 'opencode:glm-5', 'reasoning': 'low'}))
    default = resolver.execute(SelectionRequest())

    assert (explicit.provider, explicit.model) == ('opencode', 'glm-5')
    assert (explicit.requested_model, explicit.requested_reasoning) == ('glm-5', 'low')
    assert (default.provider, default.model) == ('ollama', 'qwen3:8b')
    assert (default.requested_model, default.requested_reasoning) == ('qwen3:8b', 'auto')
    assert registry.checked


def test_auto_mode_still_checks_agent_acl() -> None:
    """Запрос auto не обходит серверную проверку доступа к агенту."""

    class _DeniedRegistry(_Registry):
        def check_access(self, name: str | None, *, user_role: str | None = None) -> AgentSpecView:
            raise PermissionError(f'denied {name} for {user_role}')

    resolver = ResolveAgentSelectionUseCase(registry=_DeniedRegistry())

    with pytest.raises(PermissionError):
        resolver.execute(SelectionRequest(modes={'agent': 'support_assistant', 'model': 'auto'}))


def test_auto_mode_rejects_unknown_reasoning() -> None:
    """Недопустимый reasoning отклоняется и при auto-модели."""
    resolver = ResolveAgentSelectionUseCase(registry=_Registry())

    with pytest.raises(ValueError, match='Недопустимый режим reasoning'):
        resolver.execute(SelectionRequest(modes={'model': 'auto', 'reasoning': 'maximum'}))
