"""Настройки границы исполнения запусков: durable worker и метка деградации.

`worker` — режим по умолчанию и единственный путь исполнения: UI только
принимает запуск, а исполняет отдельный процесс (`python -m src.bootstrap.entrypoints.worker`),
события читаются из журнала по курсору. `inprocess` — метка деградации без
PostgreSQL: ход отклоняется, потому что исполнять запуск некому, а in-process
путь удалён.

Модуль читает только окружение: значения по умолчанию безопасны и не меняют текущее
поведение приложения, если переменные не заданы.
"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from typing import Literal, cast

__all__ = ['EXECUTION_MODE_ENV', 'RunExecutionConfig']

#: Переменная окружения с режимом исполнения.
EXECUTION_MODE_ENV = 'SISYPHUS_RUN_EXECUTION_MODE'

#: Допустимые режимы.
ExecutionMode = Literal['inprocess', 'worker']

_MODES: frozenset[str] = frozenset({'inprocess', 'worker'})


def _float(name: str, default: float, *, minimum: float, maximum: float | None = None) -> float:
    """Прочитать `float` из окружения в заданных границах либо вернуть значение по умолчанию."""
    raw = os.getenv(name, '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f'{name} должен быть числом, получено {raw!r}') from exc
    if value < minimum:
        raise ValueError(f'{name} должен быть не меньше {minimum}, получено {value}')
    if maximum is not None and value > maximum:
        raise ValueError(f'{name} должен быть не больше {maximum}, получено {value}')
    return value


def _int(name: str, default: int, *, minimum: int) -> int:
    """Прочитать целое из окружения либо вернуть значение по умолчанию."""
    raw = os.getenv(name, '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f'{name} должен быть целым числом, получено {raw!r}') from exc
    if value < minimum:
        raise ValueError(f'{name} должен быть не меньше {minimum}, получено {value}')
    return value


def _bool(name: str, default: bool) -> bool:
    """Прочитать булев флаг из окружения."""
    raw = os.getenv(name, '').strip().lower()
    if not raw:
        return default
    return raw in {'1', 'true', 'yes', 'on'}


def _per_user_limit() -> int | None:
    """Прочитать лимит одновременных запусков пользователя; 0 — без лимита."""
    value = _int('SISYPHUS_MAX_ACTIVE_RUNS_PER_USER', 5, minimum=0)
    return value or None


@dataclass(frozen=True, slots=True)
class RunExecutionConfig:
    """Настройки исполнения запусков.

    Attributes:
        mode: `worker` — единственный режим исполнения и значение по умолчанию;
            `inprocess` — деградация без PostgreSQL: ход отклоняется, потому что
            исполнять запуск некому.
        worker_poll_seconds: Пауза между опросами очереди, когда она пуста.
        worker_lease_seconds: Длительность lease; heartbeat — треть от неё.
        worker_claim_batch: Сколько кандидатов забирать за один тик.
        worker_max_concurrent_runs: Сколько запусков исполнять одновременно.
        worker_max_active_runs_per_user: Сколько запусков одного пользователя
            могут быть `running`; `None` (0 в env) — без лимита.
        worker_allow_multiple: Разрешить несколько run-worker'ов на одной БД.
        worker_drain_seconds: Сколько ждать активные запуски после SIGTERM.
        worker_delta_flush_ms: Потолок паузы между записями батчированных дельт,
            миллисекунды; `0` — только порог символов.
        worker_id: Идентификатор процесса-исполнителя (`host:pid` по умолчанию).
        approval_ttl_hours: Сколько proposal может ждать решения (TTL).
    """

    mode: ExecutionMode = 'worker'
    worker_poll_seconds: float = 0.5
    worker_lease_seconds: float = 30.0
    worker_claim_batch: int = 5
    worker_max_concurrent_runs: int = 4
    worker_max_active_runs_per_user: int | None = 5
    worker_allow_multiple: bool = False
    worker_drain_seconds: float = 30.0
    worker_delta_flush_ms: float = 100.0
    worker_id: str = ''
    approval_ttl_hours: float = 24.0

    @classmethod
    def load(cls) -> RunExecutionConfig:
        """Собрать настройки из окружения (валидируя значения).

        Raises:
            ValueError: Если режим или числовые параметры некорректны.
        """
        raw_mode = os.getenv(EXECUTION_MODE_ENV, '').strip().lower() or 'worker'
        if raw_mode not in _MODES:
            allowed = ', '.join(sorted(_MODES))
            raise ValueError(f'{EXECUTION_MODE_ENV} должен быть одним из: {allowed}; получено {raw_mode!r}')
        worker_id = os.getenv('SISYPHUS_WORKER_ID', '').strip() or f'{platform.node() or "host"}:{os.getpid()}'
        return cls(
            mode=cast('ExecutionMode', raw_mode),
            worker_poll_seconds=_float('SISYPHUS_WORKER_POLL_SECONDS', 0.5, minimum=0.05),
            worker_lease_seconds=_float('SISYPHUS_WORKER_LEASE_SECONDS', 30.0, minimum=3.0),
            worker_claim_batch=_int('SISYPHUS_WORKER_CLAIM_BATCH', 5, minimum=1),
            worker_max_concurrent_runs=_int('SISYPHUS_WORKER_MAX_CONCURRENT_RUNS', 4, minimum=1),
            worker_max_active_runs_per_user=_per_user_limit(),
            worker_allow_multiple=_bool('SISYPHUS_WORKER_ALLOW_MULTIPLE', False),
            worker_drain_seconds=_float('SISYPHUS_WORKER_DRAIN_SECONDS', 30.0, minimum=0.0),
            worker_delta_flush_ms=_float(
                'SISYPHUS_WORKER_DELTA_FLUSH_MS',
                100.0,
                minimum=0.0,
                maximum=1000.0,
            ),
            worker_id=worker_id,
            approval_ttl_hours=_float('SISYPHUS_APPROVAL_TTL_HOURS', 24.0, minimum=1.0),
        )
