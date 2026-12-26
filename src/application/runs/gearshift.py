"""Применение начального резолва CognitiveGearshift на приёме хода.

Сценарий не доверяет порту как источнику правды: любой сбой или невалидный
ответ откатывает запуск на baseline-выбор, сохраняя requested-контракт и
запрещая машине передач активный сдвиг (`gearshift_gear=''`). В логи идут
только структурные поля без пользовательского текста и секретов.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from src.application.runs.dto import GearshiftRequest, GearshiftResolution

if TYPE_CHECKING:
    from src.application.runs.dto import RunRecord
    from src.application.runs.ports import GearshiftResolverPort
    from src.application.shared.dto import SelectionResult

_log = logging.getLogger(__name__)

#: Допустимые значения активной передачи в записи запуска и состоянии графа.
GEARSHIFT_GEAR_VALUES: frozenset[str] = frozenset({'', 'low', 'standard', 'high'})

__all__ = [
    'GEARSHIFT_GEAR_VALUES',
    'GearshiftApplication',
    'GearshiftRequest',
    'GearshiftResolution',
    'apply_gearshift',
    'record_with_gearshift',
]


@dataclass(frozen=True, slots=True)
class GearshiftApplication:
    """Итог резолва для приёма: resolved-выбор и состояние передачи.

    Attributes:
        selection: Выбор агента с resolved provider/model/reasoning; requested
            поля сохраняются для записи в `app.runs`.
        gear: Активная передача (`''`, если машина передач не активна/fail-open).
        fallback: `True`, если резолвер упал или вернул невалидный результат.
        reason: Машинная причина решения без пользовательского текста.
    """

    selection: SelectionResult
    gear: str = ''
    fallback: bool = False
    reason: str = ''


async def apply_gearshift(
    *,
    resolver: GearshiftResolverPort | None,
    selection: SelectionResult,
    run_id: str,
    prompt: str,
) -> GearshiftApplication:
    """Применить резолвер, если запрошен auto-режим модели или reasoning.

    Любое исключение или невалидный ответ порта трактуются fail-open: запуск
    сохраняет baseline provider/model/reasoning, `gearshift_gear=''` и
    requested-поля пользователя.
    """
    if resolver is None:
        return GearshiftApplication(selection=selection)
    requested_model = (selection.requested_model or selection.model or '').strip()
    requested_reasoning = (selection.requested_reasoning or selection.reasoning_effort or '').strip()
    if requested_model.lower() not in {'auto', 'best'} and requested_reasoning.lower() != 'auto':
        return GearshiftApplication(selection=selection)
    request = GearshiftRequest(
        run_id=run_id,
        prompt=prompt,
        baseline_provider=selection.provider,
        baseline_model=selection.model,
        baseline_reasoning=selection.reasoning_effort,
        requested_model=requested_model,
        requested_reasoning=requested_reasoning,
    )
    try:
        resolved = await resolver.resolve(request=request)
    except Exception as exc:  # noqa: BLE001 - fail-open: сбой резолвера не отменяет приём
        _log.warning(
            'gearshift: резолвер недоступен, остаётся baseline',
            extra={
                'code': 'gearshift_accept_fallback',
                'run_id': run_id,
                'reason': 'resolver_exception',
                'error_type': type(exc).__name__,
            },
        )
        return GearshiftApplication(selection=selection, fallback=True, reason='resolver_exception')
    parsed = _validate_resolution(resolved)
    if parsed is None:
        _log.warning(
            'gearshift: резолвер вернул невалидный результат, остаётся baseline',
            extra={
                'code': 'gearshift_accept_fallback',
                'run_id': run_id,
                'reason': 'invalid_result',
                'error_type': type(resolved).__name__,
            },
        )
        return GearshiftApplication(selection=selection, fallback=True, reason='invalid_result')
    if parsed.fallback:
        return GearshiftApplication(
            selection=selection,
            gear='',
            fallback=True,
            reason=parsed.reason or 'fallback',
        )
    gear = parsed.gear if parsed.gear in GEARSHIFT_GEAR_VALUES else ''
    return GearshiftApplication(
        selection=replace(
            selection,
            provider=parsed.provider,
            model=parsed.model,
            reasoning_effort=parsed.reasoning,
        ),
        gear=gear,
        fallback=False,
        reason=parsed.reason or 'resolved',
    )


def _validate_resolution(raw: object) -> GearshiftResolution | None:
    """Проверить обязательные поля ответа порта; невалидный ответ — `None`."""
    gear: object = getattr(raw, 'gear', None)
    provider: object = getattr(raw, 'provider', None)
    model: object = getattr(raw, 'model', None)
    reasoning: object = getattr(raw, 'reasoning', None)
    fallback: object = getattr(raw, 'fallback', None)
    reason: object = getattr(raw, 'reason', '')
    if not isinstance(gear, str) or gear not in GEARSHIFT_GEAR_VALUES:
        return None
    if not isinstance(provider, str) or not isinstance(model, str) or not isinstance(reasoning, str):
        return None
    if not isinstance(fallback, bool):
        return None
    if fallback and gear:
        return None
    return GearshiftResolution(
        gear=gear,
        provider=provider,
        model=model,
        reasoning=reasoning,
        fallback=fallback,
        reason=reason if isinstance(reason, str) else '',
    )


def record_with_gearshift(
    record: RunRecord, *, selection: SelectionResult, application: GearshiftApplication
) -> RunRecord:
    """Собрать запись запуска с resolved-выбором и состоянием передачи."""
    return replace(
        record,
        provider=selection.provider,
        model=selection.model,
        reasoning=selection.reasoning_effort,
        requested_model=selection.requested_model or selection.model,
        requested_reasoning=selection.requested_reasoning or selection.reasoning_effort,
        gearshift_gear=application.gear,
    )
