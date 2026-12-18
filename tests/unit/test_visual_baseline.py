"""Временные каталоги визуального baseline: очистка после успеха и сохранение при расхождении."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest

from tests.support import visual_baseline
from tests.support.visual_baseline import assert_screenshot

if TYPE_CHECKING:
    from collections.abc import Mapping


class _Page:
    """Минимальная страница Playwright, записывающая факт снимка."""

    def __init__(self) -> None:
        self.screenshots: list[Path] = []

    def set_viewport_size(self, viewport: Mapping[str, int]) -> None:
        del viewport

    def wait_for_timeout(self, milliseconds: int) -> None:
        del milliseconds

    def screenshot(self, *, path: str, full_page: bool, animations: str, caret: str) -> None:
        del full_page, animations, caret
        target = Path(path)
        target.write_bytes(b'png')
        self.screenshots.append(target)


def _prepare(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, share: float) -> _Page:
    baselines = tmp_path / 'baselines'
    baselines.mkdir()
    (baselines / 'login-light.png').write_bytes(b'baseline')
    monkeypatch.setattr(visual_baseline, '_BASELINE_DIR', baselines)
    monkeypatch.setattr(visual_baseline, '_diff_share', lambda expected, actual: (share, None))
    monkeypatch.delenv(visual_baseline._UPDATE_ENV, raising=False)
    return _Page()


def test_assert_screenshot_removes_actual_dir_after_match(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Успешное сравнение не оставляет `sis-visual-*` каталог на диске."""
    # Arrange
    page = _prepare(tmp_path, monkeypatch, share=0.0)

    # Act
    assert_screenshot(cast('Any', page), 'login-light')

    # Assert
    actual_dir = page.screenshots[0].parent
    assert actual_dir.name.startswith('sis-visual-')
    assert not actual_dir.exists()


def test_assert_screenshot_keeps_actual_dir_on_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """При расхождении снимок остаётся для разбора, путь указан в ошибке."""
    # Arrange
    page = _prepare(tmp_path, monkeypatch, share=1.0)

    # Act
    with pytest.raises(AssertionError, match='отличается'):
        assert_screenshot(cast('Any', page), 'login-light')

    # Assert
    actual = page.screenshots[0]
    assert actual.exists()
    assert actual.parent.exists()
