"""Визуальный регресс UI: скриншот против записанного baseline.

Baseline — PNG в `tests/e2e/visual_baselines/`, записанный на стабильном снимке.
Сравнение терпит небольшой шум рендеринга (сглаживание шрифтов, субпиксельные
границы), но ловит смену палитры, размеров и порядка блоков.

Запись и обновление: `SISYPHUS_UPDATE_VISUALS=1` и прогон e2e на стабильном
снимке. Без baseline проверка пропускается, а не падает: иначе первый прогон на
чистом клоне красный без дефекта.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

# Pillow — объявленная dev-зависимость (`pillow` в pyproject): пиксельное
# сравнение visual-гейта без неё не существует, guard на отсутствие не нужен.
from PIL import Image, ImageChops

if TYPE_CHECKING:
    from playwright.sync_api import Page, ViewportSize

__all__ = ['assert_screenshot', 'assert_screenshots_differ']

#: Каталог baseline-снимков рядом с e2e-сценариями.
_BASELINE_DIR = Path(__file__).resolve().parents[1] / 'e2e' / 'visual_baselines'

#: Переменная, включающая запись baseline вместо сравнения.
_UPDATE_ENV = 'SISYPHUS_UPDATE_VISUALS'

#: Допустимое расхождение канала: ниже него разница считается шумом рендеринга.
_CHANNEL_TOLERANCE = 8

#: Допустимая доля пикселей, отличающихся сильнее допуска.
_MAX_DIFF_SHARE = 0.002

#: Размер viewport для снимка: фиксирован, иначе baseline несравним.
_VIEWPORT: ViewportSize = {'width': 1280, 'height': 800}


def _diff_share(expected: Path, actual: Path) -> tuple[float, tuple[int, int] | None]:
    """Доля различающихся пикселей и размеры при несовпадении габаритов.

    Args:
        expected: Путь к baseline.
        actual: Путь к текущему снимку.

    Returns:
        Пару «доля отличий, размеры baseline/снимка или None».
    """
    with Image.open(expected) as expected_image, Image.open(actual) as actual_image:
        expected_rgb = expected_image.convert('RGB')
        actual_rgb = actual_image.convert('RGB')
        if expected_rgb.size != actual_rgb.size:
            return 1.0, (expected_rgb.width * expected_rgb.height, actual_rgb.width * actual_rgb.height)
        diff = ImageChops.difference(expected_rgb, actual_rgb).convert('L')
        histogram = diff.histogram()
        total = expected_rgb.width * expected_rgb.height
        differing = sum(histogram[_CHANNEL_TOLERANCE + 1 :])
        return differing / total, None


def assert_screenshots_differ(name_a: str, name_b: str, *, min_share: float = 0.02) -> float:
    """Убедиться, что два baseline не являются одним и тем же экраном.

    Нужен для пар «светлая/тёмная тема»: сравнение каждого снимка с собственным
    baseline не поймает дубль, если тёмный режим не применился и записался
    светлый кадр.

    Args:
        name_a: Имя первого baseline без расширения.
        name_b: Имя второго baseline без расширения.
        min_share: Минимальная доля различающихся пикселей.

    Returns:
        Доля различающихся пикселей.

    Raises:
        AssertionError: Файл отсутствует, размеры не совпали или снимки слишком похожи.
    """
    first = _BASELINE_DIR / f'{name_a}.png'
    second = _BASELINE_DIR / f'{name_b}.png'
    for path in (first, second):
        assert path.exists(), f'baseline {path.name} отсутствует'
    share, sizes = _diff_share(first, second)
    assert sizes is None, f'{name_a}/{name_b}: размеры не совпали: {sizes}'
    assert share > min_share, f'{name_a}/{name_b}: снимки почти совпали ({share:.3%} ≤ {min_share:.1%})'
    return share


def assert_screenshot(page: Page, name: str) -> None:
    """Сравнить текущий экран с baseline или записать его.

    Args:
        page: Открытая страница Playwright с загруженным экраном.
        name: Имя baseline без расширения, например `today-light`.

    Raises:
        AssertionError: Снимок отличается от baseline сильнее допуска.
    """
    page.set_viewport_size(_VIEWPORT)
    page.wait_for_timeout(300)

    baseline = _BASELINE_DIR / f'{name}.png'

    if os.environ.get(_UPDATE_ENV) == '1':
        baseline.parent.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(baseline), full_page=False, animations='disabled', caret='hide')
        return

    if not baseline.exists():
        pytest.skip(f'baseline {baseline.name} отсутствует: запишите {_UPDATE_ENV}=1 на стабильном снимке')

    actual_dir = Path(tempfile.mkdtemp(prefix='sis-visual-'))
    actual = actual_dir / f'{name}.png'
    keep_actual = False
    try:
        page.screenshot(path=str(actual), full_page=False, animations='disabled', caret='hide')
        share, sizes = _diff_share(baseline, actual)
        assert sizes is None, f'{name}: размеры не совпали (baseline/снимок {sizes}); снимок: {actual}'
        assert share <= _MAX_DIFF_SHARE, f'{name}: отличается {share:.3%} пикселей; снимок: {actual}'
    except AssertionError:
        # Расхождение оставляем на диске: путь в тексте ошибки нужен для разбора.
        keep_actual = True
        raise
    finally:
        if not keep_actual:
            shutil.rmtree(actual_dir, ignore_errors=True)
