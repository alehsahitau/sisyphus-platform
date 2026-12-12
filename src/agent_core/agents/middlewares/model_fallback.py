"""Определение и фабрика `ModelFallbackMiddleware` с защитой границы приватности.

В соответствии с архитектурным правилом репозитория:
    * `get_chat_model()` всегда возвращает чистый `BaseChatModel` (без `with_fallbacks`,
      который ломает контракт `create_deep_agent` / `create_agent`);
    * резервные модели разрешаются явно в Composition Root и внедряются в
      `create_model_fallback_middleware(fallback_models=...)`;
    * автоматический переход с локального провайдера (`ollama`) на внешние облачные
      API (`mistral`, `openai`, `deepseek`, `openrouter`) по умолчанию **запрещён**
      (`allow_external_fallback=False`), чтобы сырые пользовательские данные не утекли
      во внешнее облако при локальном сбое Ollama без явного разрешения.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ModelFallbackMiddleware as _BaseModelFallbackMiddleware
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares._labels import model_label
from src.agent_core.models.settings import LOCAL_PROVIDER_NAME
from src.infrastructure.logging import get_logger, masked_error_detail

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage

_log = get_logger(__name__)

#: Множество локальных провайдеров, не отправляющих данные во внешние облака.
LOCAL_PROVIDERS: frozenset[str] = frozenset({LOCAL_PROVIDER_NAME, 'vllm', 'local'})


class FallbackPrivacyError(ValueError):
    """Попытка настроить fallback с локального провайдера на внешний API без `allow_external_fallback=True`."""


def validate_fallback_privacy(
    *,
    primary_provider: str | None,
    fallback_providers: Sequence[str],
    allow_external_fallback: bool = False,
) -> None:
    """Проверить соблюдение границы приватности `Local -> Cloud` для fallback-цепочки.

    Args:
        primary_provider: Имя основного провайдера агента (например, `'ollama'`).
        fallback_providers: Имена резервных провайдеров.
        allow_external_fallback: Разрешён ли явно выход во внешние облачные API.

    Raises:
        FallbackPrivacyError: Если основной провайдер локальный, среди резервных есть
            внешний облачный провайдер и `allow_external_fallback=False`.
    """
    if allow_external_fallback or not fallback_providers:
        return

    norm_primary = (primary_provider or LOCAL_PROVIDER_NAME).strip().lower()
    if norm_primary not in LOCAL_PROVIDERS:
        return

    external = [prov.strip().lower() for prov in fallback_providers if prov.strip().lower() not in LOCAL_PROVIDERS]
    if external:
        _log.fatal(
            'нарушение границы приватности: попытка fallback из локального контура во внешнее облако',
            extra={
                'primary_provider': norm_primary,
                'external_fallbacks': external,
                'allow_external_fallback': allow_external_fallback,
            },
        )
        raise FallbackPrivacyError(
            f'Запрещён неявный fallback с локального провайдера {norm_primary!r} '
            f'на внешние облачные провайдеры {external} при allow_external_fallback=False. '
            'Разрешите fallback явно в конфигурации агента или используйте локальный резерв.'
        )


class ModelFallbackMiddleware(_BaseModelFallbackMiddleware):
    """`ModelFallbackMiddleware` с логированием переключений на резервные модели (`WARNING`) и исчерпания (`ERROR`)."""

    name = 'ModelFallbackMiddleware'

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage:
        """Синхронный вызов модели с логированием переключения на fallback."""
        primary_label = model_label(request.model)
        try:
            return handler(request)
        except GraphBubbleUp:
            raise
        except Exception as exc:  # noqa: BLE001 - в точке fallback перехватываем любой сбой модели
            last_exception: Exception = exc
            _log.warning(
                'сбой основной модели, переключение на резервную модель (fallback)',
                extra={
                    'primary_model': primary_label,
                    'error_type': type(exc).__name__,
                    'detail': masked_error_detail(exc),
                },
            )

        for idx, fallback_model in enumerate(self.models, start=1):
            fb_label = model_label(fallback_model)
            try:
                response = handler(request.override(model=fallback_model))
            except GraphBubbleUp:
                raise
            except Exception as exc:  # noqa: BLE001 - переходим к следующей резервной модели
                last_exception = exc
                _log.warning(
                    'резервная модель также завершилась сбоем',
                    extra={
                        'fallback_index': idx,
                        'fallback_model': fb_label,
                        'error_type': type(exc).__name__,
                        'detail': masked_error_detail(exc),
                    },
                )
            else:
                _log.warning(
                    'вызов модели выполнен через резервную модель (fallback)',
                    extra={
                        'primary_model': primary_label,
                        'fallback_index': idx,
                        'fallback_model': fb_label,
                    },
                )
                return response

        _log.error(
            'все резервные модели исчерпаны без успеха',
            extra={
                'primary_model': primary_label,
                'fallback_count': len(self.models),
                'error_type': type(last_exception).__name__,
            },
        )
        raise last_exception

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        """Асинхронный вызов модели с логированием переключения на fallback."""
        primary_label = model_label(request.model)
        try:
            return await handler(request)
        except GraphBubbleUp:
            raise
        except Exception as exc:  # noqa: BLE001 - в точке fallback перехватываем любой сбой модели
            last_exception: Exception = exc
            _log.warning(
                'сбой основной модели, переключение на резервную модель (fallback)',
                extra={
                    'primary_model': primary_label,
                    'error_type': type(exc).__name__,
                    'detail': masked_error_detail(exc),
                },
            )

        for idx, fallback_model in enumerate(self.models, start=1):
            fb_label = model_label(fallback_model)
            try:
                response = await handler(request.override(model=fallback_model))
            except GraphBubbleUp:
                raise
            except Exception as exc:  # noqa: BLE001 - переходим к следующей резервной модели
                last_exception = exc
                _log.warning(
                    'резервная модель также завершилась сбоем',
                    extra={
                        'fallback_index': idx,
                        'fallback_model': fb_label,
                        'error_type': type(exc).__name__,
                        'detail': masked_error_detail(exc),
                    },
                )
            else:
                _log.warning(
                    'вызов модели выполнен через резервную модель (fallback)',
                    extra={
                        'primary_model': primary_label,
                        'fallback_index': idx,
                        'fallback_model': fb_label,
                    },
                )
                return response

        _log.error(
            'все резервные модели исчерпаны без успеха',
            extra={
                'primary_model': primary_label,
                'fallback_count': len(self.models),
                'error_type': type(last_exception).__name__,
            },
        )
        raise last_exception


def create_model_fallback_middleware(
    fallback_models: Sequence[BaseChatModel],
    *,
    primary_provider: str | None = None,
    fallback_providers: Sequence[str] = (),
    allow_external_fallback: bool = False,
) -> ModelFallbackMiddleware:
    """Создать новый экземпляр `ModelFallbackMiddleware` из явно внедрённых моделей.

    Args:
        fallback_models: Непустая последовательность предварительно собранных
            экземпляров `BaseChatModel` в порядке приоритета переключения.
        primary_provider: Имя основного провайдера (для проверки политики приватности).
        fallback_providers: Имена профилей резервных провайдеров (для проверки приватности).
        allow_external_fallback: Явное разрешение на fallback из локального контура в облако.

    Returns:
        Новый экземпляр `ModelFallbackMiddleware`.

    Raises:
        ValueError: Если `fallback_models` пуст.
        FallbackPrivacyError: Если нарушена политика приватности `Local -> Cloud`.
    """
    if not fallback_models:
        raise ValueError('create_model_fallback_middleware требует хотя бы одну резервную модель в fallback_models')

    validate_fallback_privacy(
        primary_provider=primary_provider,
        fallback_providers=fallback_providers,
        allow_external_fallback=allow_external_fallback,
    )

    first_model, *additional_models = list(fallback_models)
    return ModelFallbackMiddleware(first_model, *additional_models)
