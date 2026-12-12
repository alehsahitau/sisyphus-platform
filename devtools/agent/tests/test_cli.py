"""Точка входа toolkit: версия и коды выхода."""

from __future__ import annotations

import runpy
import sys

import pytest

from sisyphus_devtools import __version__


def test_module_version(capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    """`python -m sisyphus_devtools --version` печатает одну версию проекта."""
    monkeypatch.setattr(sys, 'argv', ['sisyphus_devtools', '--version'])

    with pytest.raises(SystemExit) as exit_info:
        runpy.run_module('sisyphus_devtools', run_name='__main__')

    assert exit_info.value.code == 0
    assert capsys.readouterr().out.strip() == __version__
