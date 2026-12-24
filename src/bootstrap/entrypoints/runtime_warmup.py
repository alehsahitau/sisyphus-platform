"""Прогрев runtime worker'а до приёма запусков.

Ленивые импорты SDK провайдеров и компиляция графов (`create_deep_agent`,
субагенты) стоят секунды и иначе попадают в первый пользовательский ход.
Прогрев переносит эту цену на старт процесса: он выполняется внутри
advisory-lock, после проверки провайдера, чтобы проигравший lock процесс не
платил за него впустую.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.agent_core.models.providers import preload_integrations
from src.infrastructure.logging import get_logger

if TYPE_CHECKING:
    from src.bootstrap.container import AppContainer

_log = get_logger(__name__)

__all__ = ['warm_runtime']


async def warm_runtime(container: AppContainer) -> None:
    """Предзагрузить интеграции провайдеров и собрать базовые графы.

    Каждый агент прогревается отдельно: несобранная спека не отменяет прогрев
    остальных. Сбой прогрева не останавливает worker — первый ход соберёт граф
    штатно, только дороже.

    `get_handle` выбран намеренно вместо `warmup()`: persistence и middleware
    уже привязаны при сборке контейнера, а handle попадает в тот же кэш, из
    которого его берёт обычный ход. Трейсинг остаётся таким, каким его задал
    `AgentRuntimeConfig`, а не включается принудительно.
    """
    try:
        imported = preload_integrations()
    except Exception as exc:  # noqa: BLE001 - прогрев не должен мешать старту
        _log.warning(
            'runtime: интеграции провайдеров не предзагружены',
            extra={'error_type': type(exc).__name__},
        )
    else:
        _log.info('runtime: интеграции провайдеров предзагружены', extra={'modules': list(imported)})

    registry = getattr(container, 'registry', None)
    if registry is None:
        return
    names = registry.warmup_names()
    warmed: list[str] = []
    for name in names:
        try:
            await registry.get_handle(name)
        except Exception as exc:  # noqa: BLE001 - один агент не отменяет остальные
            _log.error(
                'runtime: агент не прогрет',
                extra={'agent': name, 'error_type': type(exc).__name__},
                exc_info=True,
            )
        else:
            warmed.append(name)
    _log.info('runtime: базовые агенты прогреты', extra={'agents': warmed, 'count': len(warmed)})
