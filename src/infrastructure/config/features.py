"""Фичи интерфейса, которые видны до реализации (`config/features.toml`, `FEATURES_`).

Три состояния, а не булев флаг: `soon` показывает действие в интерфейсе, но
неактивным («скоро»), `off` убирает его совсем, `on` включает. Булев флаг не
различает «ещё не сделано» и «аварийно выключено», и тогда отключение фичи
выглядит как её отсутствие.

Смысл файла — не настройка стенда, а продуктовое решение: какие действия уже
обещаны пользователю. Скрепка пока `soon`: файла как контекста чата ещё нет. Микрофон — `on`:
распознавание идёт локально (faster-whisper на CPU), звук не покидает стенд.
Ассистент поддержки поставляется включённым: флаг гасит и пункт рейла, и
регистрацию агента в worker'е.
"""

from __future__ import annotations

from enum import StrEnum
from typing import ClassVar

from src.infrastructure.config.app_config import BaseAppConfig


class FeatureState(StrEnum):
    """Видимость и доступность действия интерфейса."""

    OFF = 'off'
    SOON = 'soon'
    ON = 'on'


class FeatureConfig(BaseAppConfig):
    """Состояние ещё не включённых действий интерфейса.

    Новое действие получает поле здесь, а не отдельный флаг в `UiConfig`:
    оформление описывает внешний вид, а не готовность функции.
    """

    model_config = BaseAppConfig.build_config(env_prefix='FEATURES_')
    config_files: ClassVar[tuple[str, ...]] = ('config/features.toml',)

    composer_mic: FeatureState = FeatureState.ON
    composer_attach: FeatureState = FeatureState.SOON
    support_assistant: FeatureState = FeatureState.OFF

    def check_invariants(self) -> None:
        """Сквозных ограничений нет: состояние проверяет `FeatureState`.

        Метод объявлен явно, потому что базовый класс требует решения для
        каждого конфига, а не унаследованного «всё в порядке». Когда появится
        зависимость (например, `on` требует поднятого сервиса), проверка живёт
        здесь.
        """
