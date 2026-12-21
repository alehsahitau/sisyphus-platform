"""Общие хелперы секций workspace без импорта Reflex-состояния.

Секции работают с Protocol-представлениями и фейками тестов, поэтому язык и
запись сообщения вынесены сюда один раз: поля сообщения остаются контрактом
каждого представления.
"""

from __future__ import annotations

from src.ui_reflex.i18n.catalog import DEFAULT_LOCALE

__all__ = ['locale_of', 'set_section_notice']


def locale_of(view: object) -> str:
    """Язык представления; фейк без поля `locale` получает RU-фолбэк."""
    return str(getattr(view, 'locale', DEFAULT_LOCALE))


def set_section_notice(view: object, prefix: str, text: str, kind: str = 'info') -> None:
    """Записать `<prefix>_notice` и `<prefix>_notice_kind` одной операцией.

    Текст и тон пишутся вместе, иначе цвет сообщения отстаёт от его содержания;
    префикс сохраняет контракт полей конкретного Protocol-представления.
    """
    setattr(view, f'{prefix}_notice', text)
    setattr(view, f'{prefix}_notice_kind', kind)
