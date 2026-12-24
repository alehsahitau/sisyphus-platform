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

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ModelFallbackMiddleware as _BaseModelFallbackMiddleware
from langchain.agents.middleware.model_fallback import should_fallback_on
from langgraph.errors import GraphBubbleUp

from src.agent_core.agents.middlewares._labels import model_label
from src.agent_core.models.settings import LOCAL_PROVIDER_NAME
from src.infrastructure.logging import get_logger, masked_error_detail

if TYPE_CHECKING:
    from collections.abc import Awaitable

    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage

_log = get_logger(__name__)

#: Условие переключения на резервную модель: типы исключений или предикат.
type FallbackOn = tuple[type[Exception], ...] | Callable[[Exception], bool]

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
    """`ModelFallbackMiddleware` с логированием переключений на резервные модели (`WARNING`) и исчерпания (`ERROR`).

    Сам цикл перебора, проверка `fallback_on` и санитизация провайдер-специфичных
    cache-полей остаются в базовом `ModelFallbackMiddleware` pinned LangChain:
    здесь только наблюдаемость попыток без копирования контракта.
    """

    name = 'ModelFallbackMiddleware'

    def _fallback_index(self, model: BaseChatModel) -> int:
        """Вернуть 1-based позицию резервной модели в списке."""
        return next((index for index, item in enumerate(self.models, start=1) if item is model), 0)

    def _log_attempt_failure(
        self,
        *,
        request: ModelRequest[Any],
        primary_model: BaseChatModel,
        primary_label: str,
        exc: Exception,
    ) -> None:
        """Залогировать сбой попытки, не подменяя решение базового цикла о переходе."""
        detail = masked_error_detail(exc)
        if request.model is primary_model:
            if not should_fallback_on(exc, self.fallback_on):
                return
            _log.warning(
                'сбой основной модели, переключение на резервную модель (fallback)',
                extra={
                    'primary_model': primary_label,
                    'error_type': type(exc).__name__,
                    'detail': detail,
                },
            )
            return
        _log.warning(
            'резервная модель также завершилась сбоем',
            extra={
                'fallback_index': self._fallback_index(request.model),
                'fallback_model': model_label(request.model),
                'error_type': type(exc).__name__,
                'detail': detail,
            },
        )

    def _log_attempt_success(
        self,
        *,
        request: ModelRequest[Any],
        primary_model: BaseChatModel,
        primary_label: str,
    ) -> None:
        """Залогировать успешный вызов резервной модели."""
        if request.model is primary_model:
            return
        _log.warning(
            'вызов модели выполнен через резервную модель (fallback)',
            extra={
                'primary_model': primary_label,
                'fallback_index': self._fallback_index(request.model),
                'fallback_model': model_label(request.model),
            },
        )

    def _log_exhausted(
        self,
        *,
        primary_label: str,
        exc: Exception,
        attempts: int,
    ) -> None:
        """Залогировать исчерпание резервных моделей, когда базовый цикл пробовал их."""
        if attempts <= 1 or not should_fallback_on(exc, self.fallback_on):
            return
        _log.error(
            'все резервные модели исчерпаны без успеха',
            extra={
                'primary_model': primary_label,
                'fallback_count': len(self.models),
                'error_type': type(exc).__name__,
            },
        )

    def wrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], ModelResponse[Any]],
    ) -> ModelResponse[Any] | AIMessage:
        """Синхронный вызов модели с логированием переключения на fallback."""
        primary_label = model_label(request.model)
        attempts = [0]

        def _observed(attempt_request: ModelRequest[Any]) -> ModelResponse[Any]:
            attempts[0] += 1
            try:
                response = handler(attempt_request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                self._log_attempt_failure(
                    request=attempt_request,
                    primary_model=request.model,
                    primary_label=primary_label,
                    exc=exc,
                )
                raise
            self._log_attempt_success(
                request=attempt_request,
                primary_model=request.model,
                primary_label=primary_label,
            )
            return response

        try:
            return super().wrap_model_call(request, _observed)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            self._log_exhausted(primary_label=primary_label, exc=exc, attempts=attempts[0])
            raise

    async def awrap_model_call(
        self,
        request: ModelRequest[Any],
        handler: Callable[[ModelRequest[Any]], Awaitable[ModelResponse[Any]]],
    ) -> ModelResponse[Any] | AIMessage:
        """Асинхронный вызов модели с логированием переключения на fallback."""
        primary_label = model_label(request.model)
        attempts = [0]

        async def _observed(attempt_request: ModelRequest[Any]) -> ModelResponse[Any]:
            attempts[0] += 1
            try:
                response = await handler(attempt_request)
            except GraphBubbleUp:
                raise
            except Exception as exc:
                self._log_attempt_failure(
                    request=attempt_request,
                    primary_model=request.model,
                    primary_label=primary_label,
                    exc=exc,
                )
                raise
            self._log_attempt_success(
                request=attempt_request,
                primary_model=request.model,
                primary_label=primary_label,
            )
            return response

        try:
            return await super().awrap_model_call(request, _observed)
        except GraphBubbleUp:
            raise
        except Exception as exc:
            self._log_exhausted(primary_label=primary_label, exc=exc, attempts=attempts[0])
            raise


def create_model_fallback_middleware(
    fallback_models: Sequence[BaseChatModel],
    *,
    primary_provider: str | None = None,
    fallback_providers: Sequence[str] = (),
    allow_external_fallback: bool = False,
    fallback_on: FallbackOn = (Exception,),
) -> ModelFallbackMiddleware:
    """Создать новый экземпляр `ModelFallbackMiddleware` из явно внедрённых моделей.

    Args:
        fallback_models: Непустая последовательность предварительно собранных
            экземпляров `BaseChatModel` в порядке приоритета переключения.
        primary_provider: Имя основного провайдера (для проверки политики приватности).
        fallback_providers: Имена профилей резервных провайдеров (для проверки приватности).
        allow_external_fallback: Явное разрешение на fallback из локального контура в облако.
        fallback_on: Типы исключений или предикат, при которых пробуется резервная модель.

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
    return ModelFallbackMiddleware(first_model, *additional_models, fallback_on=fallback_on)
