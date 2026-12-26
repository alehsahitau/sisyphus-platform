"""Выбор модели и reasoning плюс состояние черновика/карточки ветки.

Mixin диалога: поля и computed vars читают каталог моделей и метаданные ветки,
не зная о маршрутах и событиях приёма хода. Вынесено из `conversation.py`,
чтобы модуль диалога оставался в пределах лимита размера.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import reflex as rx

from src.ui_reflex.chat import models as chat_models
from src.ui_reflex.i18n import resolve

__all__ = [
    'ModelSelectionMixin',
    'branch_count_label',
    'has_branch_card',
    'turn_modes',
]


def turn_modes(
    *,
    selected_agent_id: str,
    selected_model: str,
    model_options: list[chat_models.ModelOptionRow],
    selected_reasoning: str,
) -> dict[str, str]:
    """Собрать `modes` хода с безопасным уровнем reasoning выбранной модели."""
    modes: dict[str, str] = {}
    if selected_agent_id:
        modes['agent'] = selected_agent_id
    if selected_model:
        modes['model'] = selected_model
    safe_reasoning = chat_models.normalize_reasoning(model_options, selected_model, selected_reasoning)
    if safe_reasoning:
        modes['reasoning'] = safe_reasoning
    return modes


def has_branch_card(
    *,
    has_fork_draft: bool,
    branch_title: str,
    branch_excerpt: str,
    branch_count: int,
    branch_created_at: str,
) -> bool:
    """Показывать ли карточку ответвления: черновик или открытая ветка."""
    return has_fork_draft or bool(branch_title or branch_excerpt or branch_count > 0 or branch_created_at)


def branch_count_label(*, has_fork_draft: bool, source_count: int, branch_count: int, locale: str) -> str:
    """Подпись числа сообщений в основе ветки (пусто без счётчика)."""
    count = source_count if has_fork_draft else branch_count
    if count <= 0:
        return ''
    return resolve('chat.fork.messages', locale, count=count)


class ModelSelectionMixin(rx.State, mixin=True):
    """Поля выбора модели/reasoning и метаданные ветки для диалога."""

    if TYPE_CHECKING:
        locale: str

    #: Модели для селектора: встроенные провайдеры + пользовательские.
    #: Значения — JSON-примитивы: строки, числа, bool/None и списки примитивов.
    model_options: list[chat_models.ModelOptionRow] = []  # noqa: RUF012 - class-level state Reflex
    selected_model: str = ''
    #: Агент разговора; пусто — серверный дефолт (нужен для второго хода и поддержки).
    selected_agent_id: str = ''
    #: Модель выбрана пользователем вручную — автопредвыбор её не перебивает.
    model_manual: bool = False
    selected_reasoning: str = 'auto'
    model_notice: str = ''
    #: Черновик ответвления: до первого send серверная запись не создаётся.
    source_conversation_id: str = ''
    source_run_id: str = ''
    source_title: str = ''
    source_excerpt: str = ''
    source_count: int = 0
    has_fork_draft: bool = False
    #: Ветка открытого разговора из `page.fork` (без идентификаторов источника).
    branch_title: str = ''
    branch_excerpt: str = ''
    branch_count: int = 0
    branch_created_at: str = ''
    branch_created_at_iso: str = ''

    @rx.var
    def model_labels(self) -> list[str]:
        """Подписи моделей для селектора (Radix принимает только строки)."""
        return chat_models.model_labels(self.model_options, self.locale)

    @rx.var
    def model_option_views(self) -> list[dict[str, str]]:
        """Строки low-level селектора модели с брендом, метой и hover-подсказкой."""
        return chat_models.model_option_views(self.model_options, self.locale)

    @rx.var
    def selected_model_label(self) -> str:
        """Подпись выбранной модели для контролируемого селектора."""
        return chat_models.selected_model_label(self.model_options, self.selected_model, self.locale)

    @rx.var
    def selected_model_compact_label(self) -> str:
        """Короткая однострочная подпись выбранной модели для триггера параметров."""
        return chat_models.compact_selected_model_label(self.model_options, self.selected_model, self.locale)

    @rx.var
    def selected_model_brand(self) -> str:
        """Бренд выбранной модели для значка триггера."""
        return chat_models.selected_model_brand(self.model_options, self.selected_model)

    @rx.var
    def selected_model_capabilities(self) -> str:
        """Полная подсказка о возможностях выбранной модели."""
        return chat_models.selected_model_capabilities(self.model_options, self.selected_model, self.locale)

    @rx.var
    def model_select_aria_label(self) -> str:
        """Доступное имя селектора модели: назначение и выбранная модель."""
        base = resolve('chat.model', self.locale)
        label = chat_models.selected_model_label(self.model_options, self.selected_model, self.locale).strip()
        return f'{base}: {label}' if label else base

    @rx.var
    def reasoning_order(self) -> list[str]:
        """Допустимые raw-уровни reasoning для выбранной модели."""
        return list(chat_models.available_reasoning_levels(self.model_options, self.selected_model))

    @rx.var
    def reasoning_labels(self) -> list[str]:
        """Локализованные подписи допустимых уровней для выбранной модели."""
        return chat_models.reasoning_labels_for(self.model_options, self.selected_model, self.locale)

    @rx.var
    def reasoning_select_aria_label(self) -> str:
        """Доступное имя селектора reasoning: назначение и выбранный уровень."""
        base = resolve('chat.reasoning', self.locale)
        level = chat_models.reasoning_label(self.selected_reasoning, self.locale)
        return f'{base}: {level}'

    @rx.var
    def selected_reasoning_label(self) -> str:
        """Локализованная подпись выбранной глубины для триггера и селектора."""
        return chat_models.reasoning_label(self.selected_reasoning, self.locale)

    @rx.var
    def has_branch_card(self) -> bool:
        """Показывать ли карточку ответвления: черновик fork или открытая ветка."""
        return has_branch_card(
            has_fork_draft=self.has_fork_draft,
            branch_title=self.branch_title,
            branch_excerpt=self.branch_excerpt,
            branch_count=self.branch_count,
            branch_created_at=self.branch_created_at,
        )

    @rx.var
    def branch_count_label(self) -> str:
        """Подпись числа сообщений в основе ветки (пусто, если счётчика нет)."""
        return branch_count_label(
            has_fork_draft=self.has_fork_draft,
            source_count=self.source_count,
            branch_count=self.branch_count,
            locale=self.locale,
        )

    @rx.event
    def set_selected_model(self, value: str) -> None:
        """Выбрать модель для следующих запусков."""
        chat_models.set_selected_model(self, value)

    @rx.event
    def select_model_label(self, label: str) -> None:
        """Выбрать модель по подписи из Radix-селектора."""
        chat_models.select_model_by_label(self, label, locale=self.locale)

    @rx.event
    def set_selected_reasoning(self, value: str) -> None:
        """Выбрать уровень reasoning для следующих запусков."""
        chat_models.select_reasoning(self, value)

    @rx.event
    def select_reasoning_label(self, label: str) -> None:
        """Выбрать уровень reasoning по локализованной подписи из селектора."""
        value = chat_models.reasoning_value_from_label(label, self.locale)
        chat_models.select_reasoning(self, value)
