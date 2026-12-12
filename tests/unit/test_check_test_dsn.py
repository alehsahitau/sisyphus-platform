"""DB-gate: понятная инструкция вместо трейсбека при отсутствии тестовой DSN."""

from __future__ import annotations

from typing import TYPE_CHECKING

from scripts.ops.check_test_dsn import _ENV, main

if TYPE_CHECKING:
    import pytest


def test_missing_dsn_explains_what_to_set(monkeypatch: pytest.MonkeyPatch, capsys: object) -> None:
    """Без переменной гейт падает кодом 2 и называет переменную, а не стек."""
    monkeypatch.delenv(_ENV, raising=False)

    assert main() == 2
    captured = capsys.readouterr()  # type: ignore[attr-defined]
    assert _ENV in captured.err
    assert 'make.exe db-setup' in captured.err


def test_present_dsn_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """С заданной DSN проверка не мешает прогону."""
    monkeypatch.setenv(_ENV, 'postgresql://user:pass@localhost:5432/sisyphus_test')

    assert main() == 0
