"""CognitiveGearshift: чистые передачи low/standard/high и детектор циклов.

Домен хранит пороги Score, шаг передачи на одну ступень, hysteresis/dwell,
лимит сдвигов и детектор повторов сигнатур. Сигнатуры — уже хэшированные
строки; текст сообщений, аргументы инструментов и секреты сюда не попадают.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

__all__ = [
    'GEARSHIFT_PROMPT_MAX_CHARS',
    'GEARSHIFT_SCORE_MAX',
    'GEARSHIFT_SCORE_MIN',
    'GEARSHIFT_SIGNATURE_WINDOW',
    'GEARSHIFT_TRUNCATION_MARKER',
    'GEAR_ORDER',
    'Gear',
    'GearShiftDecision',
    'SemanticLoopDetector',
    'append_signature',
    'decide_gear_shift',
    'gear_for_score',
    'is_repeated_signature',
    'next_gear',
    'signature_digest',
    'truncate_for_gearshift',
]

#: Предел текста пользователя, который видит классификатор сложности.
GEARSHIFT_PROMPT_MAX_CHARS = 2000

#: Явный маркер обрезки: модель отличает усечённый текст от полного.
GEARSHIFT_TRUNCATION_MARKER = '… [truncated]'

#: Диапазон оценки сложности `Score` (три критерия от простого к сложному).
GEARSHIFT_SCORE_MIN = 0.0
GEARSHIFT_SCORE_MAX = 2.0

#: Сколько последних сигнатур держит ограниченное окно детектора.
GEARSHIFT_SIGNATURE_WINDOW = 4


class Gear(StrEnum):
    """Ступень CognitiveGearshift."""

    LOW = 'low'
    STANDARD = 'standard'
    HIGH = 'high'

    @property
    def order(self) -> int:
        """Индекс ступени от `low` к `high`."""
        return GEAR_ORDER.index(self)

    @classmethod
    def parse(cls, value: str) -> Gear:
        """Привести строку к `Gear`.

        Raises:
            ValueError: Если значение не является допустимой ступенью.
        """
        if isinstance(value, cls):
            return value
        normalized = str(value).strip().lower()
        for gear in cls:
            if gear.value == normalized:
                return gear
        raise ValueError(f'недопустимая ступень gearshift: {value!r}')


#: Порядок ступеней от низкой к высокой.
GEAR_ORDER: tuple[Gear, ...] = (Gear.LOW, Gear.STANDARD, Gear.HIGH)


@dataclass(frozen=True, slots=True)
class GearShiftDecision:
    """Решение чистого автомата передач без побочных эффектов.

    Attributes:
        gear: Ступень после решения (при отказе — текущая).
        shifted: Выполнен ли сдвиг передачи.
        reason: Причина `shift`, `already`, `max_shifts` или `dwell`.
    """

    gear: Gear
    shifted: bool
    reason: str


def gear_for_score(score: float, low_threshold: float, high_threshold: float) -> Gear:
    """Выбрать целевую ступень по сложности `Score` и порогам гистерезиса.

    Raises:
        ValueError: Пороги или score не конечны либо вне допустимого диапазона.
    """
    _validate_thresholds(low_threshold, high_threshold)
    numeric = _validate_score(score)
    if numeric >= float(high_threshold):
        return Gear.HIGH
    if numeric <= float(low_threshold):
        return Gear.LOW
    return Gear.STANDARD


def next_gear(current: Gear, target: Gear) -> Gear:
    """Сдвинуть передачу на одну ступень в сторону цели."""
    source = Gear.parse(current)
    destination = Gear.parse(target)
    if destination.order > source.order:
        return GEAR_ORDER[min(len(GEAR_ORDER) - 1, source.order + 1)]
    if destination.order < source.order:
        return GEAR_ORDER[max(0, source.order - 1)]
    return source


def decide_gear_shift(
    current: Gear,
    target: Gear,
    *,
    calls_since_shift: int,
    shifts_used: int,
    max_shifts: int,
    min_dwell_calls: int,
) -> GearShiftDecision:
    """Решить сдвиг с шагом на одну ступень, dwell и лимитом сдвигов за run.

    Raises:
        ValueError: Отрицательные счётчики/лимиты или неизвестная ступень.
    """
    source = Gear.parse(current)
    destination = Gear.parse(target)
    calls = _non_negative_int('calls_since_shift', calls_since_shift)
    used = _non_negative_int('shifts_used', shifts_used)
    limit = _non_negative_int('max_shifts', max_shifts)
    dwell = _non_negative_int('min_dwell_calls', min_dwell_calls)
    if destination is source:
        return GearShiftDecision(gear=source, shifted=False, reason='already')
    if used >= limit:
        return GearShiftDecision(gear=source, shifted=False, reason='max_shifts')
    if calls < dwell:
        return GearShiftDecision(gear=source, shifted=False, reason='dwell')
    return GearShiftDecision(gear=next_gear(source, destination), shifted=True, reason='shift')


def signature_digest(raw: str) -> str:
    """Вернуть SHA-256 нормализованного текста сигнатуры без хранения текста."""
    normalized = ' '.join(str(raw).split()).casefold()
    return hashlib.sha256(normalized.encode('utf-8')).hexdigest()


def append_signature(
    signatures: Sequence[str],
    signature: str,
    *,
    window: int = GEARSHIFT_SIGNATURE_WINDOW,
) -> tuple[str, ...]:
    """Добавить сигнатуру в ограниченное окно последних хэшей."""
    if window < 1:
        return ()
    items = [item for item in signatures if isinstance(item, str) and item][-(window - 1) :]
    if isinstance(signature, str) and signature:
        items.append(signature)
    return tuple(items[-window:])


def is_repeated_signature(signatures: Sequence[str], *, repeats: int) -> bool:
    """Проверить повтор последней сигнатуры `repeats` раз подряд.

    Raises:
        ValueError: Если `repeats` меньше единицы.
    """
    count = _positive_int('repeats', repeats)
    if len(signatures) < count:
        return False
    tail = list(signatures[-count:])
    if not all(isinstance(item, str) and item for item in tail):
        return False
    return all(item == tail[0] for item in tail)


@dataclass(frozen=True, slots=True)
class SemanticLoopDetector:
    """Ограниченный детектор одинаковых подряд идущих сигнатур хода.

    Attributes:
        repeats: Сколько одинаковых сигнатур подряд считается циклом.
        window: Максимальная длина окна последних сигнатур.
    """

    repeats: int = 2
    window: int = GEARSHIFT_SIGNATURE_WINDOW

    def __post_init__(self) -> None:
        """Проверить положительные границы детектора.

        Raises:
            ValueError: Если `repeats < 1`, `window < 1` или окно меньше порога.
        """
        count = _positive_int('repeats', self.repeats)
        size = _positive_int('window', self.window)
        if size < count:
            raise ValueError('window должен быть не меньше repeats')

    def record(self, signatures: Sequence[str], signature: str) -> tuple[str, ...]:
        """Записать новую сигнатуру и вернуть обновлённое окно."""
        return append_signature(signatures, signature, window=self.window)

    def is_loop(self, signatures: Sequence[str]) -> bool:
        """Вернуть `True`, если хвост сигнатур повторяется `repeats` раз подряд."""
        return is_repeated_signature(signatures, repeats=self.repeats)

    def breaker_open(self, signatures: Sequence[str]) -> bool:
        """Синоним `is_loop` для потребителей, читающих состояние breaker."""
        return self.is_loop(signatures)


def truncate_for_gearshift(text: str, limit: int = GEARSHIFT_PROMPT_MAX_CHARS) -> str:
    """Ограничить пользовательский текст с явным маркером обрезки."""
    cleaned = str(text).strip()
    if limit < 1:
        return ''
    if len(cleaned) <= limit:
        return cleaned
    return f'{cleaned[:limit].rstrip()}{GEARSHIFT_TRUNCATION_MARKER}'


def _validate_thresholds(low_threshold: float, high_threshold: float) -> None:
    """Проверить конечность и порядок порогов complexity.

    Raises:
        ValueError: Если пороги не числа, не конечны, вне `[0, 2]` или low >= high.
    """
    if isinstance(low_threshold, bool) or not isinstance(low_threshold, int | float):
        raise ValueError('low_threshold должен быть числом')
    if isinstance(high_threshold, bool) or not isinstance(high_threshold, int | float):
        raise ValueError('high_threshold должен быть числом')
    low = float(low_threshold)
    high = float(high_threshold)
    if not (math.isfinite(low) and math.isfinite(high)):
        raise ValueError('пороги complexity должны быть конечными числами')
    if not (GEARSHIFT_SCORE_MIN <= low < high <= GEARSHIFT_SCORE_MAX):
        raise ValueError('пороги complexity должны удовлетворять 0 <= low < high <= 2')


def _validate_score(score: float) -> float:
    """Проверить конечность и диапазон `Score`.

    Raises:
        ValueError: Если оценка не число, не конечна или вне `[0, 2]`.
    """
    if isinstance(score, bool) or not isinstance(score, int | float):
        raise ValueError('score должен быть числом')
    numeric = float(score)
    if not math.isfinite(numeric) or not (GEARSHIFT_SCORE_MIN <= numeric <= GEARSHIFT_SCORE_MAX):
        raise ValueError('score должен быть конечным числом в диапазоне 0..2')
    return numeric


def _non_negative_int(name: str, value: int) -> int:
    """Проверить неотрицательный целочисленный счётчик.

    Raises:
        ValueError: Если значение bool/не int или отрицательно.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{name} должен быть неотрицательным целым')
    return value


def _positive_int(name: str, value: int) -> int:
    """Проверить положительный целочисленный параметр.

    Raises:
        ValueError: Если значение bool/не int или <= 0.
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f'{name} должен быть положительным целым')
    return value
