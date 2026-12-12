"""Метаданные пакета: случайная публикация на PyPI должна быть запрещена."""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import cast

_ROOT = Path(__file__).resolve().parents[2]


def _project() -> dict[str, object]:
    """Прочитать `[project]` из `pyproject.toml`."""
    data = tomllib.loads((_ROOT / 'pyproject.toml').read_text(encoding='utf-8'))
    return cast('dict[str, object]', data['project'])


def test_proprietary_license_declared() -> None:
    """Лицензия проприетарная, а не открытая по умолчанию."""
    assert _project()['license'] == 'LicenseRef-Proprietary'


def test_package_marked_private() -> None:
    """Classifier `Private :: Do Not Upload` блокирует публикацию на PyPI."""
    classifiers = _project()['classifiers']
    assert isinstance(classifiers, list)
    assert 'Private :: Do Not Upload' in classifiers
    assert 'License :: Other/Proprietary License' in classifiers


def test_license_file_declared() -> None:
    """Метаданные ссылаются на файл лицензии, а не только на SPDX-идентификатор."""
    assert _project()['license-files'] == ['LICENSE']
