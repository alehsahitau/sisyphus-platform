"""Статусы запуска и соединения: подписи, тона и клиентское состояние канала.

`ConnectionStatus` — клиентское состояние: ошибка чтения журнала не меняет
статус запуска и никогда не превращается в `interrupted`.
"""

from __future__ import annotations

import pytest

from src.application.events import RunStatus
from src.ui_reflex.projection.status import (
    CONNECTION_STATUSES,
    RUN_STATUS_TONES,
    ConnectionStatus,
    run_status_label,
)


def test_every_run_status_has_a_tone() -> None:
    """Тон есть у каждого статуса: бейдж не остаётся без цвета."""
    assert set(RUN_STATUS_TONES) == {status.value for status in RunStatus}


def test_run_status_label_is_localized_and_unknown_falls_back_to_raw() -> None:
    """Известный статус переведён, неизвестный честно показывается как есть."""
    translated = run_status_label(RunStatus.COMPLETED, 'ru')

    assert translated
    assert translated != RunStatus.COMPLETED.value
    assert run_status_label('weird-status') == 'weird-status'


def test_connection_status_is_separate_from_run_status() -> None:
    """Статус канала — закрытый набор, не пересекающийся со статусами запуска."""
    assert {'connected', 'reconnecting', 'detached'} == CONNECTION_STATUSES
    assert ConnectionStatus.DETACHED.value in CONNECTION_STATUSES
    assert not set(CONNECTION_STATUSES) & {status.value for status in RunStatus}


@pytest.mark.parametrize('status', list(RunStatus))
def test_run_status_label_supports_enum_input(status: RunStatus) -> None:
    """Подпись принимает и enum, и строку без расхождения."""
    assert run_status_label(status, 'ru') == run_status_label(status.value, 'ru')
