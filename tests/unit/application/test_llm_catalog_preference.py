"""Селектор чата: основная модель пользователя видна и предвыбрана.

Модели из профиля в каталог попадали и раньше, но выбор всегда оставался на
первой встроенной: пользователь добавлял провайдера с основной моделью и не
видел этого в чате. Здесь закреплены два шага — каталог помечает основную модель
провайдера, а селектор выбирает её, пока пользователь не выбрал другое явно.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from src.application.llm.dto import ModelOptionView
from src.application.llm.service import UserLLMProviderService
from src.domain.llm_provider import LLMCompatibility, UserLLMProvider
from src.ui_reflex.chat.models import load_model_options

if TYPE_CHECKING:
    from src.application.llm.ports import UserLLMProviderRepositoryPort


@dataclass
class _View:
    """Минимальный набор полей, которые меняет загрузчик селектора."""

    model_options: list[dict[str, Any]]
    selected_model: str
    selected_reasoning: str = 'high'
    model_notice: str = ''
    model_manual: bool = False


class _Repository:
    """Провайдеры пользователя: только чтение, как в каталоге."""

    def __init__(self, providers: list[UserLLMProvider]) -> None:
        self._providers = providers

    async def list_for_user(self, *, user_id: str) -> list[UserLLMProvider]:
        return [item for item in self._providers if item.user_id == user_id]


class _Catalog:
    """Сервис-заглушка: отдать заранее собранный каталог."""

    def __init__(self, options: list[ModelOptionView]) -> None:
        self._options = options

    async def catalog(self, *, user_id: str) -> list[ModelOptionView]:
        return list(self._options)


class _Container:
    def __init__(self, service: Any) -> None:
        self.user_llm_service = service


def _provider(*, provider_id: str, default_model: str, models: tuple[str, ...] = ()) -> UserLLMProvider:
    return UserLLMProvider(
        provider_id=provider_id,
        user_id='usr_1',
        label=provider_id.title(),
        base_url='https://example.test/v1',
        compatibility=LLMCompatibility.OPENAI_CHAT,
        default_model=default_model,
        models=models,
    )


async def test_catalog_marks_provider_default_model() -> None:
    """Основная модель провайдера помечается, и только первая по порядку."""
    service = UserLLMProviderService(
        repository=cast(
            'UserLLMProviderRepositoryPort',
            _Repository(
                [
                    _provider(provider_id='first', default_model='model-a', models=('model-b',)),
                    _provider(provider_id='second', default_model='model-c'),
                ]
            ),
        ),
        builtin_models={'ollama': 'qwen3:8b'},
    )

    # Act
    options = await service.catalog(user_id='usr_1')

    # Assert
    preferred = [item.id for item in options if item.preferred]
    assert preferred == ['first:model-a']


async def test_selector_preselects_user_default_model() -> None:
    """Пустой выбор заменяется основной моделью пользователя, а не первой встроенной."""
    view = _View(model_options=[], selected_model='')
    catalog = _Catalog(
        [
            ModelOptionView(id='ollama:qwen3:8b', label='ollama · qwen3:8b'),
            ModelOptionView(id='mine:prod', label='Mine · prod', preferred=True),
        ]
    )

    # Act
    await load_model_options(view, _Container(catalog), user_id='usr_1')

    # Assert
    assert view.selected_model == 'mine:prod'


async def test_automatic_builtin_is_replaced_by_provider_default() -> None:
    """Автопредвыбор встроенной модели уступает основной модели провайдера.

    Селектор открывался на первой встроенной модели, и после подключения
    провайдера запуск уходил на неё — выглядело как «провайдер не работает».
    """
    view = _View(model_options=[], selected_model='ollama:qwen3:8b')
    catalog = _Catalog(
        [
            ModelOptionView(id='ollama:qwen3:8b', label='ollama · qwen3:8b'),
            ModelOptionView(id='mine:prod', label='Mine · prod', preferred=True),
        ]
    )

    # Act
    await load_model_options(view, _Container(catalog), user_id='usr_1')

    # Assert
    assert view.selected_model == 'mine:prod'


async def test_selector_keeps_explicit_choice() -> None:
    """Явный выбор пользователя не перебивается настройкой профиля."""
    view = _View(model_options=[], selected_model='ollama:qwen3:8b', model_manual=True)
    catalog = _Catalog(
        [
            ModelOptionView(id='ollama:qwen3:8b', label='ollama · qwen3:8b'),
            ModelOptionView(id='mine:prod', label='Mine · prod', preferred=True),
        ]
    )

    # Act
    await load_model_options(view, _Container(catalog), user_id='usr_1')

    # Assert
    assert view.selected_model == 'ollama:qwen3:8b'


async def test_selector_falls_back_when_model_disappeared() -> None:
    """Исчезнувшая модель заменяется основной моделью пользователя."""
    view = _View(model_options=[], selected_model='gone:model')
    catalog = _Catalog([ModelOptionView(id='mine:prod', label='Mine · prod', preferred=True)])

    # Act
    await load_model_options(view, _Container(catalog), user_id='usr_1')

    # Assert
    assert view.selected_model == 'mine:prod'
