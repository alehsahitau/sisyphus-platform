"""Тексты ошибок LLM-провайдера в настройках.

Контракт: причина отказа формы провайдера видна пользователю, а не сводится к
общему «Команда отклонена.»; секреты и URL в текст не попадают.
"""

from __future__ import annotations

from src.application.errors import InvalidCommandError
from src.ui_reflex.workspace.sections.errors import llm_error


def test_invalid_command_keeps_specific_reason() -> None:
    """Причина валидации формы доходит до пользователя дословно."""
    # Arrange
    exc = InvalidCommandError('Укажите хотя бы одну модель провайдера.')

    # Act
    text = llm_error(exc, 'ru')

    # Assert
    assert text == 'Укажите хотя бы одну модель провайдера.'


def test_unknown_exception_falls_back_to_generic_provider_error() -> None:
    """Безымянная ошибка не раскрывает внутренние детали."""
    # Act
    text = llm_error(RuntimeError('secret-key rejected at https://internal'), 'ru')

    # Assert
    assert 'secret-key' not in text
    assert 'internal' not in text
    assert text


def test_english_locale_does_not_show_russian_server_text() -> None:
    """Английский интерфейс получает локализованную подпись, а не русскую строку."""
    # Arrange
    exc = InvalidCommandError('Укажите хотя бы одну модель провайдера.')

    # Act
    text = llm_error(exc, 'en')

    # Assert
    assert text == 'The command was rejected.'
