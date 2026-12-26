"""Определение и фабрика `ToolErrorMiddleware` для перехвата и маскирования ошибок инструментов.

Модуль экспортирует класс `ToolErrorMiddleware` из `langchain.agents.middleware` и
явную фабричную функцию `create_tool_error_middleware()`. Глобальные экземпляры
на уровне модуля не создаются — инстанцирование выполняется при сборке агента.

Правило композиции с `ToolRetryMiddleware`:
    `ToolErrorMiddleware` не выполняет повторов сам по себе. При совместном
    использовании с `ToolRetryMiddleware` размещайте `ToolErrorMiddleware`
    **снаружи** (внешняя позиция в списке `middleware=`), а внутренний `ToolRetryMiddleware`    конфигурируйте с `on_failure='error'`, чтобы после исчерпания попыток
    исключение доходило до `ToolErrorMiddleware`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from langchain.agents.middleware import ToolErrorMiddleware

from src.infrastructure.logging import get_logger
from src.infrastructure.masking import mask_text

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Sequence

    from langchain.agents.middleware.types import ToolCallRequest
    from langchain_core.messages import ContentBlock
    from langchain_core.tools import BaseTool

    #: Тип синхронного обработчика ошибки инструмента.
    type ToolErrorHandler = Callable[[Exception, ToolCallRequest], str | list[ContentBlock] | None]

    #: Тип асинхронного обработчика ошибки инструмента.
    type AsyncToolErrorHandler = Callable[[Exception, ToolCallRequest], Awaitable[str | list[ContentBlock] | None]]

_log = get_logger(__name__)

#: Максимальная длина очищенного текста ошибки, возвращаемого модели в `ToolMessage`.
_MAX_ERROR_DETAIL_CHARS: int = 400


def format_safe_tool_error(
    exc: Exception,
    request: ToolCallRequest,
    *,
    mask_errors: bool = True,
    include_detail: bool = True,
    redactor: Callable[[str], str] | None = None,
) -> str:
    """Сформировать безопасное описание ошибки инструмента без утечки секретов и PII.

    Args:
        exc: Исключение, возникшее при исполнении инструмента.
        request: Контекст вызова инструмента (`ToolCallRequest`).
        mask_errors: Прогонять ли текст ошибки через `mask_text`.
        include_detail: Включать ли замаскированный текст исключения (если `False`,
            возвращается только имя класса исключения).
        redactor: Узкий редактирующий вызов из composition root: заменяет
            известные значения секретов запуска на маску до логирования и
            возврата в `ToolMessage`.

    Returns:
        Безопасная строка для `ToolMessage(status='error')`.
    """
    tool_name = request.tool.name if request.tool else str(request.tool_call.get('name') or 'unknown_tool')
    exc_type = type(exc).__name__

    if not include_detail:
        _log.warning(
            'ошибка выполнения инструмента (детали скрыты)',
            extra={'tool': tool_name, 'error_type': exc_type},
        )
        return (
            f"Инструмент '{tool_name}' завершился ошибкой {exc_type}. "
            'Проверьте входные аргументы или выберите альтернативный шаг.'
        )

    # mask → redactor → truncate: обрезка до маскирования может разрезать ключ/email и обойти regex.
    detail = mask_text(str(exc).strip()) if mask_errors else str(exc).strip()
    if redactor is not None:
        detail = redactor(detail)
    raw_detail = detail[:_MAX_ERROR_DETAIL_CHARS]
    safe_detail = raw_detail
    _log.warning(
        'ошибка выполнения инструмента перехвачена ToolErrorMiddleware',
        extra={'tool': tool_name, 'error_type': exc_type, 'detail': safe_detail},
    )
    if safe_detail:
        return (
            f"Инструмент '{tool_name}' завершился ошибкой {exc_type}: {safe_detail}. "
            'Исправьте аргументы вызова или продолжите без этого инструмента.'
        )
    return (
        f"Инструмент '{tool_name}' завершился ошибкой {exc_type}. "
        'Исправьте аргументы вызова или продолжите без этого инструмента.'
    )


def default_tool_error_handler(exc: Exception, request: ToolCallRequest) -> str:
    """Стандартный синхронный обработчик ошибок инструментов с маскированием PII."""
    return format_safe_tool_error(exc, request, mask_errors=True, include_detail=True)


async def default_async_tool_error_handler(exc: Exception, request: ToolCallRequest) -> str:
    """Стандартный асинхронный обработчик ошибок инструментов с маскированием PII."""
    return format_safe_tool_error(exc, request, mask_errors=True, include_detail=True)


def create_tool_error_middleware(
    *,
    on_error: ToolErrorHandler | None = None,
    aon_error: AsyncToolErrorHandler | None = None,
    tools: Sequence[BaseTool | str] | None = None,
    mask_errors: bool = True,
    include_detail: bool = True,
    redactor: Callable[[str], str] | None = None,
) -> ToolErrorMiddleware[Any, Any]:
    """Создать новый экземпляр `ToolErrorMiddleware` с явным внедрением обработчиков.

    Служебные исключения LangGraph (`GraphBubbleUp`, включая `interrupt()`)
    всегда пробрасываются наверх нативно внутри `ToolErrorMiddleware`.

    Args:
        on_error: Кастомный синхронный обработчик `(exc, request) -> str | None`.
            При `None` создаётся безопасный обработчик с `mask_text`.
        aon_error: Кастомный асинхронный обработчик `(exc, request) -> Awaitable[str | None]`.
            При `None` используется синхронный/асинхронный дефолтный обработчик.
        tools: Ограничить перехват указанным списком инструментов (или их имён);
            при `None` применяется ко всем инструментам агента.
        mask_errors: Маскировать ли секреты и PII в тексте ошибки дефолтного обработчика.
        include_detail: Включать ли текст ошибки (после маскирования) в `ToolMessage`.
        redactor: Узкий редактирующий вызов из composition root для известных
            значений секретов текущего запуска.

    Returns:
        Новый экземпляр `ToolErrorMiddleware`.
    """

    def _redact(text: str) -> str:
        return redactor(text) if redactor is not None else text

    def _sync_handler(exc: Exception, req: ToolCallRequest) -> str | list[ContentBlock] | None:
        if on_error is not None:
            out = on_error(exc, req)
            if isinstance(out, str):
                return _redact(mask_text(out) if mask_errors else out)
            return out
        return format_safe_tool_error(
            exc,
            req,
            mask_errors=mask_errors,
            include_detail=include_detail,
            redactor=redactor,
        )

    async def _async_handler(exc: Exception, req: ToolCallRequest) -> str | list[ContentBlock] | None:
        if aon_error is not None:
            out = await aon_error(exc, req)
            if isinstance(out, str):
                return _redact(mask_text(out) if mask_errors else out)
            return out
        return _sync_handler(exc, req)

    tool_list = list(tools) if tools is not None else None
    return ToolErrorMiddleware(
        _sync_handler,
        aon_error=_async_handler,
        tools=tool_list,
    )
