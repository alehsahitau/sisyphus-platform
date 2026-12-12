"""Разрешение выбранного агента и серверная ACL-валидация выбора модели."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from src.application.shared.dto import SelectionRequest, SelectionResult, SelectionSource
from src.domain.llm_provider import PROVIDER_ID_PATTERN

if TYPE_CHECKING:
    from collections.abc import Mapping
    from typing import Any

    from src.application.identity.ports import AgentRegistryPort

#: Префикс команды выбора агента (`agent.select.<agent_id>`).
STARTER_AGENT_COMMAND_PREFIX = 'agent.select.'

#: Разрешённые значения уровня рассуждений.
ALLOWED_REASONING_EFFORTS: frozenset[str] = frozenset({'auto', 'high', 'low'})

#: Допустимый идентификатор модели: буквы, цифры, точка, дефис, слэш, двоеточие.
_MODEL_ID = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$')


class ResolveAgentSelectionUseCase:
    """Сценарий разрешения выбранного агента и серверной ACL-валидации (`SelectionResolver`).

    Приоритет источников (выбор агента):
        `command -> modes -> session -> profile -> default`.
    """

    def __init__(
        self,
        *,
        registry: AgentRegistryPort,
        allowed_providers: tuple[str, ...] = ('ollama', 'mistral', 'openai', 'deepseek'),
        default_provider: str = 'ollama',
        default_models: Mapping[str, str] | None = None,
        allow_user_providers: bool = True,
    ) -> None:
        """Инициализировать `ResolveAgentSelectionUseCase`."""
        self._registry = registry
        self._allowed_providers = frozenset(allowed_providers)
        self._default_provider = default_provider
        self._default_models = dict(default_models or {})
        self._allow_user_providers = allow_user_providers

    def execute(self, request: SelectionRequest) -> SelectionResult:
        """Разрешить и провалидировать выбор агента, провайдера и уровня reasoning.

        Args:
            request: Входной `SelectionRequest` из UI.

        Returns:
            Провалидированный `SelectionResult`.

        Raises:
            UnknownAgentError / AgentAccessDeniedError: Если клиент передал несуществующий
                или запрещённый по роли идентификатор агента.
            ValueError: Если передан недопустимый провайдер или режим reasoning.
        """
        candidate_agent, source = self._pick_agent_candidate(request)
        spec = self._registry.check_access(candidate_agent, user_role=request.user_role)
        resolved_agent_id = spec.name

        modes = request.modes or {}
        provider, model = self._resolve_model(modes, spec)
        reasoning = (modes.get('reasoning') or 'auto').strip().lower()
        if reasoning not in ALLOWED_REASONING_EFFORTS:
            raise ValueError(f'Недопустимый режим reasoning в modes: {reasoning!r}')

        return SelectionResult(
            agent_id=resolved_agent_id,
            provider=provider,
            model=model,
            reasoning_effort=reasoning,
            source=source,
        )

    def _resolve_model(self, modes: dict[str, str], spec: Any) -> tuple[str, str]:
        """Разобрать `modes.model` как `provider` или `provider:model`.

        Raises:
            ValueError: Провайдер запрещён, идентификатор невалиден или для
                пользовательского провайдера не выбрана модель.
        """
        raw = (modes.get('model') or '').strip()
        provider, model = raw, ''
        if ':' in raw:
            provider, model = (part.strip() for part in raw.split(':', 1))
        if not provider:
            provider = (spec.provider or self._default_provider).strip().lower()
        provider = 'ollama' if provider in {'qwen3', 'ollama'} else provider
        model = model.strip()
        if provider in self._allowed_providers:
            model = model or self._default_models.get(provider, '')
        else:
            if not self._allow_user_providers:
                raise ValueError(f'Недопустимый профиль модели в modes: {provider!r}')
            if not PROVIDER_ID_PATTERN.match(provider):
                raise ValueError(f'Недопустимый профиль модели в modes: {provider!r}')
            if not model:
                raise ValueError('Для пользовательского провайдера выберите модель.')
        if model and not _MODEL_ID.match(model):
            raise ValueError(f'Недопустимый идентификатор модели: {model!r}')
        return provider, model

    def _pick_agent_candidate(self, request: SelectionRequest) -> tuple[str | None, SelectionSource]:
        """Определить кандидата `agent_id` и его `SelectionSource` по цепочке приоритетов."""
        if request.command:
            cmd = request.command.strip()
            if cmd.startswith(STARTER_AGENT_COMMAND_PREFIX):
                target = cmd.removeprefix(STARTER_AGENT_COMMAND_PREFIX).strip()
                if target:
                    return target, SelectionSource.COMMAND
            elif cmd in self._registry.names():
                return cmd, SelectionSource.COMMAND

        modes = request.modes or {}
        mode_agent = (modes.get('agent') or '').strip()
        if mode_agent:
            return mode_agent, SelectionSource.MODES

        if request.session_agent_id and request.session_agent_id.strip():
            return request.session_agent_id.strip(), SelectionSource.SESSION

        if request.chat_profile and request.chat_profile.strip():
            return request.chat_profile.strip(), SelectionSource.PROFILE

        return self._registry.default_agent, SelectionSource.DEFAULT


__all__ = ['ALLOWED_REASONING_EFFORTS', 'STARTER_AGENT_COMMAND_PREFIX', 'ResolveAgentSelectionUseCase']
