"""Аргументы генерации: каталог `[models.*]`, `omit` и маппинг провайдеров."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import SecretStr, ValidationError

from src.agent_core.models.args import (
    params_conflicts,
    validate_args_for_kind,
)
from src.agent_core.models.errors import ProviderConfigError
from src.agent_core.models.factory import _resolve_profile, get_chat_model, reset_model_cache
from src.agent_core.models.settings import (
    LLMConfig,
    LocalProviderProfile,
    MistralProfile,
    ModelArgsSection,
    OpenAIProfile,
    ProviderKind,
    split_model_key,
)


def test_split_model_key_preserves_model_case() -> None:
    """Провайдер нормализуется, идентификатор модели — нет."""
    assert split_model_key('OpenAI:Qwen/Qwen3-8B') == ('openai', 'Qwen/Qwen3-8B')


def test_llm_config_normalizes_model_keys_and_rejects_duplicates() -> None:
    """Ключи каталога сравнимы независимо от регистра провайдера."""
    config = LLMConfig(
        default_provider='openai',
        models={'OpenAI:Qwen/Qwen3-8B': ModelArgsSection(temperature=0.7)},
    )

    assert config.model_args('openai', 'Qwen/Qwen3-8B') is not None
    assert config.model_args('openai', 'qwen/qwen3-8b') is None

    with pytest.raises(ValidationError, match='Дублирующийся ключ'):
        LLMConfig(
            models={
                'openai:Qwen/Qwen3-8B': ModelArgsSection(temperature=0.7),
                'OpenAI:Qwen/Qwen3-8B': ModelArgsSection(temperature=0.1),
            }
        )


def test_llm_config_rejects_invalid_model_key() -> None:
    """Ключ без провайдера или модели — ошибка загрузки конфига."""
    with pytest.raises(ValidationError, match='provider:model'):
        LLMConfig(models={'gpt-5': ModelArgsSection(temperature=0.2)})


def test_omit_clears_profile_fields_and_params() -> None:
    """`omit` очищает и типизированное поле, и alias в `params`."""
    base = OpenAIProfile(
        model='gpt-5.5',
        api_key=SecretStr('x'),
        temperature=0.2,
        params={'top_p': 0.9, 'user': 'sisyphus'},
    )
    entry = ModelArgsSection(omit=('temperature', 'top_p'))

    resolved = _resolve_profile(base, entry, {})

    assert resolved.temperature is None
    assert resolved.params == {'user': 'sisyphus'}


def test_explicit_model_params_win_over_catalog_but_not_omit() -> None:
    """Явный override сильнее каталога, кроме запрещённого `omit`."""
    base = OpenAIProfile(model='gpt-5.5', api_key=SecretStr('x'))
    entry = ModelArgsSection(temperature=0.7, top_p=0.9, omit=('temperature',))

    resolved = _resolve_profile(base, entry, {'temperature': 0.0, 'seed': 42})

    assert resolved.temperature is None
    assert resolved.top_p == 0.9
    assert resolved.seed == 42


def test_params_conflicts_are_alias_aware() -> None:
    """`params` не должен перекрывать SDK-алиас типизированного аргумента."""
    ollama = LocalProviderProfile(model='qwen3:8b', max_tokens=1024, params={'num_predict': 512})
    assert params_conflicts(ProviderKind.OLLAMA, ollama.params, ollama) == {'num_predict'}

    mistral = MistralProfile(model='mistral-large-latest', seed=7, params={'random_seed': 1})
    assert params_conflicts(ProviderKind.MISTRALAI, mistral.params, mistral) == {'random_seed'}


def test_resolve_profile_rejects_unsupported_agent_override() -> None:
    """Неподдерживаемый override из `AgentSpec.model_params` не доходит до SDK."""
    base = OpenAIProfile(model='gpt-4.1-mini', api_key=SecretStr('x'))

    with pytest.raises(ProviderConfigError, match='не поддерживает'):
        _resolve_profile(base, None, {'top_k': 20})


def test_validate_args_for_kind_rejects_unsupported_and_extra_body() -> None:
    """Неподдерживаемый аргумент и чужой `extra_body` падают на загрузке конфига."""
    with pytest.raises(ValueError, match='не поддерживает'):
        validate_args_for_kind(ProviderKind.OPENAI, ModelArgsSection(top_k=20))

    with pytest.raises(ValueError, match='extra_body'):
        validate_args_for_kind(
            ProviderKind.OPENAI,
            ModelArgsSection(extra_body={'top_k': 20}),
        )

    with pytest.raises(ValueError, match='omit'):
        validate_args_for_kind(ProviderKind.OPENAI, ModelArgsSection(omit=('unknown',)))

    with pytest.raises(ValueError, match='не поддерживает'):
        validate_args_for_kind(ProviderKind.OLLAMA, ModelArgsSection(min_p=0.05))


def test_get_chat_model_builds_openai_without_omitted_sampling() -> None:
    """`omit` реально убирает `temperature`/`top_p` из параметров ChatOpenAI."""
    config = LLMConfig(
        default_provider='openai',
        openai=OpenAIProfile(model='gpt-5.5', api_key=SecretStr('x'), temperature=0.2),
        models={
            'openai:gpt-5.5': ModelArgsSection(
                omit=('temperature', 'top_p'),
                reasoning_effort='medium',
            )
        },
    )

    model: Any = get_chat_model('openai', config=config)

    assert model._default_params.get('temperature') is None
    assert model._default_params.get('top_p') is None
    assert model.reasoning_effort == 'medium'
    reset_model_cache()


def test_get_chat_model_maps_ollama_args_to_constructor_fields() -> None:
    """Ollama получает sampling в атрибутах конструктора, а не в `options`."""
    config = LLMConfig(
        default_provider='ollama',
        ollama=LocalProviderProfile(model='qwen3:8b-q4_K_M'),
        models={
            'ollama:qwen3:8b-q4_K_M': ModelArgsSection(
                temperature=0.7,
                top_p=0.8,
                top_k=20,
                repetition_penalty=1.1,
                max_tokens=1024,
            )
        },
    )

    model: Any = get_chat_model('ollama', config=config)

    assert model.temperature == 0.7
    assert model.top_p == 0.8
    assert model.top_k == 20
    assert model.repeat_penalty == 1.1
    assert model.num_predict == 1024
    assert model.num_ctx == 8192
    reset_model_cache()


def test_get_chat_model_maps_mistral_seed_to_random_seed() -> None:
    """Mistral принимает seed как `random_seed`."""
    config = LLMConfig(
        default_provider='mistral',
        mistral=MistralProfile(model='mistral-large-latest', api_key=SecretStr('x')),
        models={'mistral:mistral-large-latest': ModelArgsSection(top_p=0.95, seed=7)},
    )

    model: Any = get_chat_model('mistral', config=config)

    assert model.top_p == 0.95
    assert model.random_seed == 7
    reset_model_cache()


def test_model_args_participate_in_cache_fingerprint() -> None:
    """Разные аргументы дают разные экземпляры модели, даже при одном профиле."""
    base = LLMConfig(
        default_provider='openai',
        openai=OpenAIProfile(model='gpt-4.1-mini', api_key=SecretStr('x')),
    )
    first: Any = get_chat_model(
        'openai',
        config=base.model_copy(update={'models': {'openai:gpt-4.1-mini': ModelArgsSection(temperature=0.1)}}),
    )
    second: Any = get_chat_model(
        'openai',
        config=base.model_copy(update={'models': {'openai:gpt-4.1-mini': ModelArgsSection(temperature=0.9)}}),
    )

    assert first is not second
    assert first.temperature == 0.1
    assert second.temperature == 0.9
    reset_model_cache()


def test_model_cache_is_bounded_lru(monkeypatch: pytest.MonkeyPatch) -> None:
    """Кэш моделей ограничен: вытесняется давно не используемая запись."""
    import src.agent_core.models.factory as model_factory  # noqa: PLC0415 - доступ к внутреннему кэшу

    config = LLMConfig(default_provider='ollama', ollama=LocalProviderProfile(model='base'))
    built: list[str] = []

    def _builder(profile: Any) -> str:
        model_name = str(profile.model)
        built.append(model_name)
        return model_name

    monkeypatch.setattr(model_factory, 'resolve_builder', lambda _kind: _builder)
    reset_model_cache()
    try:
        limit = model_factory._MAX_CACHED_MODELS
        for index in range(limit):
            get_chat_model('ollama', config=config, model=f'm-{index}')
        assert len(model_factory._MODELS) == limit

        # Повторное чтение m-0 делает m-1 самым старым кандидатом на вытеснение.
        cached: Any = get_chat_model('ollama', config=config, model='m-0')
        assert cached == 'm-0'
        get_chat_model('ollama', config=config, model=f'm-{limit}')

        assert len(model_factory._MODELS) == limit
        cached_values: list[Any] = list(model_factory._MODELS.values())
        assert 'm-1' not in cached_values
        assert 'm-0' in cached_values
        assert built.count('m-0') == 1
    finally:
        reset_model_cache()
