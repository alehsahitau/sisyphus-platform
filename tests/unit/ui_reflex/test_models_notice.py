"""Подсказка пустого/непрочитанного каталога моделей не теряется до рендера."""

from __future__ import annotations

from typing import Any

from src.ui_reflex.chat.models import load_model_options, select_model_by_label
from src.ui_reflex.i18n import CATALOGS


class _View:
    def __init__(self, *, model_notice: str = '') -> None:
        self.model_options: list[dict[str, Any]] = []
        self.selected_model = ''
        self.selected_reasoning = 'auto'
        self.model_notice = model_notice
        self.model_manual = False


class _Service:
    def __init__(self, *, options: list[Any] | None = None, error: Exception | None = None) -> None:
        self._options = options or []
        self._error = error

    async def catalog(self, *, user_id: str) -> list[Any]:
        del user_id
        if self._error is not None:
            raise self._error
        return list(self._options)


def _container(service: _Service) -> Any:
    return type('_Container', (), {'user_llm_service': service})()


async def test_empty_catalog_sets_not_configured_notice() -> None:
    """Пустой каталог объясняет, что модель не выбрана, а не молчит."""
    view = _View()

    await load_model_options(view, _container(_Service()), user_id='usr-1', locale='en')

    assert view.model_options == []
    assert view.model_notice == CATALOGS['en']['chat.models.not_configured']


async def test_unreadable_catalog_sets_load_failed_notice() -> None:
    """Сбой чтения каталога виден как отдельная причина, а не «не настроено»."""
    view = _View()

    await load_model_options(view, _container(_Service(error=RuntimeError('down'))), user_id='usr-1', locale='ru')

    assert view.model_notice == CATALOGS['ru']['chat.models.load_failed']


async def test_non_empty_catalog_clears_stale_notice() -> None:
    """Появившаяся модель убирает прежнюю подсказку об отсутствии каталога."""
    option = type('_Option', (), {'id': 'ollama:qwen3:8b', 'label': 'ollama · qwen3:8b', 'preferred': False})()
    view = _View(model_notice='старая подсказка')

    await load_model_options(view, _container(_Service(options=[option])), user_id='usr-1', locale='ru')

    assert view.selected_model == 'ollama:qwen3:8b'
    assert view.model_notice == ''


async def test_label_choice_is_manual_and_survives_catalog_reload() -> None:
    """Выбор модели по подписи из селектора не перебивается основной моделью."""
    # Arrange
    view = _View()
    view.model_options = [
        {'id': 'openai:main', 'label': 'OpenAI · main', 'preferred': 'true'},
        {'id': 'openai:other', 'label': 'OpenAI · other', 'preferred': ''},
    ]
    options = [
        type('_Option', (), {'id': 'openai:main', 'label': 'OpenAI · main', 'preferred': True})(),
        type('_Option', (), {'id': 'openai:other', 'label': 'OpenAI · other', 'preferred': False})(),
    ]

    # Act
    select_model_by_label(view, 'OpenAI · other')
    await load_model_options(view, _container(_Service(options=options)), user_id='usr-1', locale='ru')

    # Assert
    assert view.selected_model == 'openai:other'
    assert view.model_manual is True
