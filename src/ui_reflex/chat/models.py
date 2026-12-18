"""Каталог моделей и выбор модели для чата без Reflex-событий.

Event-хендлеры (`set_selected_model`, `select_model_label`, ...) остаются в
`ChatState`: это контракт Reflex. Здесь — только загрузка каталога и чистые
преобразования его полей; модуль не импортирует состояние, чтобы не создать
цикл `chat.state -> chat.models -> chat.state`.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

from src.application.identity.selection import ALLOWED_REASONING_EFFORTS
from src.infrastructure.logging import get_logger
from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE, resolve

if TYPE_CHECKING:
    from collections.abc import Mapping

__all__ = [
    'REASONING_LEVELS',
    'REASONING_ORDER',
    'ModelSelectionView',
    'llm_secret_entry',
    'load_model_options',
    'model_labels',
    'provider_from_model_id',
    'select_model_by_label',
    'select_reasoning',
    'selected_model_label',
    'set_selected_model',
]

_log = get_logger(__name__)

#: Допустимые уровни reasoning; остальное значение сводится к `auto`.
#: Алиас серверного набора: UI не предлагает значение, которое запуск отклонит.
REASONING_LEVELS: frozenset[str] = ALLOWED_REASONING_EFFORTS

#: Порядок вариантов в селекторе: от дешёвого к глубокому.
REASONING_ORDER: tuple[str, ...] = ('auto', 'low', 'high')

_DEFAULT_REASONING = 'auto'

#: Подсказка вместо пустого селектора: без провайдера запуск всё равно не пойдёт.
_NO_MODELS_NOTICE_KEY = 'chat.models.not_configured'


class ModelSelectionView(Protocol):
    """Поля состояния, которые меняет выбор модели."""

    model_options: list[dict[str, str]]
    selected_model: str
    selected_reasoning: str
    model_notice: str
    #: Пользователь выбирал модель руками: тогда автопредвыбор её не меняет.
    model_manual: bool


async def load_model_options(
    view: ModelSelectionView,
    container: Any,
    *,
    user_id: str,
    locale: str = DEFAULT_LOCALE,
) -> None:
    """Собрать список моделей: встроенные профили и пользовательские провайдеры.

    Сбой каталога не ломает чат: селектор пуст, причина видна в `model_notice`.
    """
    options: list[dict[str, str]] = []
    loaded = True
    service = getattr(container, 'user_llm_service', None)
    if service is not None:
        try:
            catalog = await service.catalog(user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - селектор не должен ломать чат
            _log.warning('reflex: модели провайдеров не прочитаны', extra={'error_type': type(exc).__name__})
            catalog = []
            loaded = False
        # `true`/пусто вместо bool: состояние Reflex хранит JSON-примитивы, а
        # флаг читается в селекторе как строка.
        options = [
            {'id': item.id, 'label': item.label, 'preferred': 'true' if item.preferred else ''} for item in catalog
        ]
    view.model_options = options
    if not options:
        notice_key = _NO_MODELS_NOTICE_KEY if loaded else 'chat.models.load_failed'
        view.model_notice = resolve(notice_key, locale)
        return
    view.model_notice = ''
    # Основная модель пользователя — из профиля; явный выбор в чате сильнее её.
    preferred = next((item['id'] for item in options if item.get('preferred') == 'true'), '')
    if not view.model_manual and preferred:
        # Селектор открывался на встроенной модели: после подключения провайдера
        # запуск должен идти на его основной модели, а не на первой в каталоге.
        view.selected_model = preferred
        return
    if not any(item['id'] == view.selected_model for item in options):
        # Выбранная модель исчезла из каталога — та же замена.
        view.selected_model = preferred or options[0]['id']


def model_labels(options: list[dict[str, str]]) -> list[str]:
    """Подписи моделей для Radix-селектора (он принимает только строки)."""
    return [item.get('label', '') for item in options if item.get('label')]


def selected_model_label(options: list[dict[str, str]], selected_model: str) -> str:
    """Подпись выбранной модели для контролируемого селектора."""
    for item in options:
        if item.get('id') == selected_model:
            return item.get('label', '')
    return ''


def set_selected_model(view: ModelSelectionView, value: str) -> None:
    """Выбрать модель для следующих запусков.

    Помечает выбор ручным: иначе следующий пересчёт каталога вернул бы модель
    провайдера по умолчанию и перебил осознанный выбор пользователя.
    """
    view.selected_model = value
    view.model_manual = True


def select_model_by_label(view: ModelSelectionView, label: str) -> None:
    """Выбрать модель по подписи: Radix отдаёт текст, а запуску нужен `id`."""
    for item in view.model_options:
        if item.get('label') == label:
            view.selected_model = item.get('id', '')
            return


def select_reasoning(view: ModelSelectionView, value: str) -> None:
    """Выбрать уровень reasoning; неизвестное значение не расширяет полномочия."""
    view.selected_reasoning = value if value in REASONING_LEVELS else _DEFAULT_REASONING


def provider_from_model_id(model_id: str) -> str:
    """Провайдер выбранной модели: идентификатор имеет вид `<provider>:<model>`."""
    return model_id.split(':', 1)[0] if ':' in model_id else ''


def llm_secret_entry(provider: str, keys: Mapping[str, Any]) -> dict[str, str] | None:
    """Ключ сессии выбранного провайдера в формате `run_secrets`."""
    if not provider:
        return None
    key = str(keys.get(provider) or '').strip()
    return {f'llm:{provider}': key} if key else None
