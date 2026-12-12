"""Read-only скаутинг reasoning-возможностей моделей.

Запрашивает провайдерные `/models`/`/api/show`, читает bundled
`model.profile` и ручные `[capabilities.*]` из `config/llm.toml`. Ничего не
пишет и не меняет конфигурацию.

Примеры:
    uv run python -m scripts.ops.model_capabilities
    uv run python -m scripts.ops.model_capabilities --provider openai --json
    uv run python -m scripts.ops.model_capabilities --provider deepseek --model deepseek-flash
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

from src.agent_core.models.capabilities import ReasoningCapability, ReasoningCapabilityService
from src.agent_core.models.settings import LLMConfig, split_model_key

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = ['main']


def _dedupe_pairs(pairs: Iterable[tuple[str, str]]) -> list[tuple[str, str]]:
    """Убрать пустые и повторяющиеся пары `provider, model`."""
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for provider, model in pairs:
        key = (provider.strip().lower(), model.strip())
        if key[1] and key not in seen:
            seen.add(key)
            result.append(key)
    return result


def _configured_models(config: LLMConfig, provider: str) -> list[str]:
    """Модели провайдера, упомянутые в `[models.*]`."""
    return [split_model_key(key)[1] for key in config.models if split_model_key(key)[0] == provider]


def _targets(config: LLMConfig, providers: Iterable[str], models: Iterable[str]) -> list[tuple[str, str]]:
    """Собрать пары `provider, model` для скаутинга без дублей."""
    requested = [provider.strip().lower() for provider in providers if provider.strip()]
    requested_models = [model.strip() for model in models if model.strip()]
    if requested_models:
        providers_to_use = requested or sorted({split_model_key(key)[0] for key in config.models})
        return _dedupe_pairs((provider, model) for provider in providers_to_use for model in requested_models)

    if requested:
        pairs: list[tuple[str, str]] = []
        for provider in requested:
            configured = _configured_models(config, provider)
            if configured:
                pairs.extend((provider, model) for model in configured)
            else:
                pairs.append((provider, config.profile(provider).model))
        return _dedupe_pairs(pairs)

    default_pairs = [split_model_key(key) for key in config.models]
    default_pairs.extend(
        (provider, profile.model) for provider, profile in {**config.builtin_profiles(), **config.custom}.items()
    )
    return _dedupe_pairs(default_pairs)


def _model_instance(config: LLMConfig, provider: str, model: str) -> Any:
    """Собрать модель, чтобы прочитать bundled `model.profile`; ошибка не критична."""
    try:
        from src.agent_core.models.factory import get_chat_model  # noqa: PLC0415 - тяжёлый импорт

        return get_chat_model(provider, config=config, model=model)
    except Exception as exc:  # noqa: BLE001 - диагностика продолжается без profile
        print(
            f'profile недоступен для {provider}:{model}: {type(exc).__name__}',
            file=sys.stderr,
        )
        return None


def _print_table(rows: list[tuple[str, str, ReasoningCapability]]) -> None:
    """Напечатать компактную таблицу."""
    print(f'{"provider":<16} {"model":<38} {"supported":<9} {"levels":<24} {"default":<8} {"toggle":<6} source')
    for provider, model, capability in rows:
        levels = ','.join(capability.levels) or '-'
        print(
            f'{provider:<16} {model:<38} {capability.supported!s:<9} '
            f'{levels:<24} {capability.default or "-":<8} {capability.toggle!s:<6} {capability.source}'
        )


async def _run(args: argparse.Namespace) -> int:
    """Выполнить скаутинг и напечатать результат."""
    config = LLMConfig.load()
    service = ReasoningCapabilityService(config, timeout_sec=args.timeout, ttl_sec=args.ttl)
    rows: list[tuple[str, str, ReasoningCapability]] = []
    for provider, model in _targets(config, args.provider, args.model):
        instance = None if args.no_profile else _model_instance(config, provider, model)
        capability = await service.resolve(
            provider,
            model,
            model_instance=instance,
            refresh=args.refresh,
        )
        rows.append((provider, model, capability))

    if args.json:
        payload = [{'provider': provider, 'model': model, **asdict(capability)} for provider, model, capability in rows]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        _print_table(rows)
    return 0


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    parser = argparse.ArgumentParser(description='Read-only reasoning capability scout.')
    parser.add_argument('--provider', action='append', default=[], help='провайдер; можно повторять')
    parser.add_argument('--model', action='append', default=[], help='модель; можно повторять')
    parser.add_argument('--json', action='store_true', help='печать JSON')
    parser.add_argument('--timeout', type=float, default=5.0, help='таймаут запроса, секунды')
    parser.add_argument('--ttl', type=float, default=300.0, help='TTL кэша, секунды')
    parser.add_argument('--refresh', action='store_true', help='игнорировать кэш')
    parser.add_argument('--no-profile', action='store_true', help='не собирать модель для model.profile')
    args = parser.parse_args(argv)

    try:
        return asyncio.run(_run(args))
    except Exception as exc:  # noqa: BLE001 - CLI не печатает raw-сообщения с секретами
        print(f'ошибка скаутинга: {type(exc).__name__}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
