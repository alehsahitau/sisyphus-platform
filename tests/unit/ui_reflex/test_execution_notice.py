"""Причина, по которой чат не принимает ход: текст называет деградацию."""

from __future__ import annotations

import pytest

from src.ui_reflex.workspace.sections.errors import execution_unavailable_notice


@pytest.mark.parametrize(
    ('reason', 'expected'),
    [
        (
            'mode_inprocess',
            'Режим inprocess не исполняет запуски: задайте worker и запустите make worker.',
        ),
        (
            'postgres_unavailable:OperationalError: connection refused',
            'PostgreSQL недоступен: чат отключён. Проверьте базу и перезапустите.',
        ),
        (
            None,
            'Нужен worker-режим: SISYPHUS_RUN_EXECUTION_MODE=worker + `make worker`.',
        ),
    ],
)
def test_execution_unavailable_notice_names_cause(reason: str | None, expected: str) -> None:
    """Текст выбирается по причине деградации, а не советом «смените режим»."""
    assert execution_unavailable_notice(reason) == expected
