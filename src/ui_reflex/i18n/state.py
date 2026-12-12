"""Состояние языка интерфейса и реактивная подстановка подписей.

Источник истины — `app.users.locale`: значение приходит из проверенной сессии
(`PrincipalState.locale`) и записывается сценарием `SetLocaleUseCase`. Этот класс
держит только зеркало для рендера: собственного durable-состояния у него нет,
поэтому вкладка и сессия не расходятся с профилем после reload.

Словарь подписей — обычный `dict[str, str]`, то есть JSON-примитив: Reflex
сериализует его в состояние сессии и отдаёт компонентам как Var.
"""

from __future__ import annotations

from typing import cast

import reflex as rx

from src.ui_reflex.i18n.catalog import CATALOGS, DEFAULT_LOCALE, KEYS, LOCALES, catalog_for

__all__ = ['I18nState', 't']


def t(key: str) -> rx.Var[str]:
    """Подпись каталога по ключу для компонента.

    Возвращает Var, а не строку: обращение `state.messages["key"]` компилируется
    в `state.messages?.["key"]`, поэтому переключение языка обновляет уже
    отрисованный tree без reload. Неизвестный ключ — ошибка сборки, а не пустая
    подпись в UI.

    Raises:
        KeyError: Ключа нет в каталоге.
    """
    if key not in KEYS:
        raise KeyError(f'Неизвестный ключ каталога: {key!r}')
    return cast('rx.Var[str]', I18nState.messages[key])


class I18nState(rx.State):
    """Зеркало языка интерфейса: локаль и словарь подписей для рендера."""

    #: Текущий язык интерфейса; совпадает с `users.locale` после синхронизации.
    locale: str = DEFAULT_LOCALE
    #: Плоский словарь текущей локали. Отдаётся в компоненты только на чтение.
    messages: dict[str, str] = dict(CATALOGS[DEFAULT_LOCALE])  # noqa: RUF012 - class-level state Reflex

    @rx.var
    def is_english(self) -> bool:
        """Английский интерфейс: ветки раскладки и `document.documentElement.lang`."""
        return self.locale == 'en'

    @rx.var
    def locale_options(self) -> list[dict[str, str]]:
        """Варианты переключателя: код локали и её название на самом языке."""
        return [
            {'code': code, 'label': CATALOGS[code][f'settings.language_{code}']}
            for code in LOCALES
            if f'settings.language_{code}' in CATALOGS[code]
        ]

    def apply_locale(self, locale: str) -> None:
        """Синхронизировать зеркало с локалью из проверенного principal.

        Неизвестное значение не меняет состояние: сброс уже выбранного языка из-за
        мусорного ввода хуже, чем сохранение текущего; хранимая локаль ограничена
        CHECK в `app.users.locale`.
        """
        if locale not in CATALOGS:
            return
        if locale == self.locale:
            return
        self.locale = locale
        self.messages = catalog_for(locale)
