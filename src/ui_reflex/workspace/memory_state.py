"""Состояние раздела «Память»: список, фильтры, паузы и решения владельца.

Read-модель строится в `sections/memory.py`; навигация, кадр загрузки и
флаги подсистемы приходят из `WorkspaceState` через `get_state`. Фильтр —
производная от уже загруженного списка, поэтому смена вкладки не ходит в БД.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.i18n import resolve
from src.ui_reflex.workspace.derivations import (
    filter_memories,
    normalize_memory_filter,
    partition_memories,
)
from src.ui_reflex.workspace.sections import memory as memory_section
from src.ui_reflex.workspace.support import ensure_principal

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

__all__ = ['MemoryState']


class MemoryState(rx.State):
    """Память владельца: только JSON-примитивы для карточек."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    memories: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    #: Показывать прошлые ревизии: они приходят отдельным запросом.
    memory_show_history: bool = False
    memory_notice: str = ''
    #: Тон локального сообщения: успех и отказ не должны быть одного цвета.
    memory_notice_kind: str = 'info'
    memory_read_enabled: bool = False
    memory_write_enabled: bool = False
    memory_procedural_enabled: bool = False
    memory_read_paused: bool = False
    memory_write_paused: bool = False
    #: Выбранный фильтр списка памяти; сам список не перезапрашивается.
    memory_filter: str = 'all'

    @rx.var
    def has_memories(self) -> bool:
        """Есть ли записи памяти для показа."""
        return bool(self.memories)

    @rx.var
    def has_memory_candidates(self) -> bool:
        """Есть ли кандидаты на подтверждение."""
        return any(item['is_candidate'] == '1' for item in self.memories)

    @rx.var
    def memory_history_label(self) -> str:
        """Подпись переключателя истории памяти."""
        key = 'workspace.memory.history_hide' if self.memory_show_history else 'workspace.memory.history_show'
        return resolve(key, self.locale)

    @rx.var(backend=True)
    def filtered_memories(self) -> list[dict[str, str]]:
        """Записи выбранного фильтра: производная от `memories`, источник не меняется.

        `accepted` исключает историю намеренно: это текущие подтверждённые
        предпочтения, а прошлые ревизии видны в `all` и в переключателе истории.
        """
        return filter_memories(self.memories, self.memory_filter)

    @rx.var(backend=True)
    def filtered_candidates(self) -> list[dict[str, str]]:
        """Кандидаты внутри выбранного фильтра — блок «На подтверждение»."""
        candidates, _ = partition_memories(self.memories, self.memory_filter)
        return candidates

    @rx.var(backend=True)
    def filtered_confirmed(self) -> list[dict[str, str]]:
        """Подтверждённые записи (в `all` — вместе с историей) под кандидатами."""
        _, confirmed = partition_memories(self.memories, self.memory_filter)
        return confirmed

    @rx.var
    def has_filtered_memories(self) -> bool:
        """Есть ли что показать в выбранном фильтре.

        Отдельный флаг, а не `rx.cond(list)`: пустой список в JS истинен, и
        пустое состояние не показалось бы.
        """
        return bool(self.filtered_memories)

    @rx.var
    def has_filtered_candidates(self) -> bool:
        """Есть ли кандидаты после фильтрации."""
        return bool(self.filtered_candidates)

    @rx.var
    def has_filtered_confirmed(self) -> bool:
        """Есть ли подтверждённые записи после фильтрации."""
        return bool(self.filtered_confirmed)

    async def load_section_data(self, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        """Plain-метод для оркестратора `_load_section('memory')`."""
        await memory_section.load_memories(self, container, user_id=user_id, keep_notice=keep_notice)

    def reset_content(self) -> None:
        """Убрать память и её состояние при смене/утрате principal."""
        self.locale = DEFAULT_LOCALE
        self.memories = []
        self.memory_show_history = False
        self.memory_notice = ''
        self.memory_notice_kind = 'info'
        self.memory_read_enabled = False
        self.memory_write_enabled = False
        self.memory_procedural_enabled = False
        self.memory_read_paused = False
        self.memory_write_paused = False
        self.memory_filter = 'all'

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение как состояние."""
        self.memory_notice = ''
        self.memory_notice_kind = 'info'

    @rx.event
    async def toggle_memory_read_paused(self) -> None:
        """Запретить/разрешить использование памяти в контексте и поиске."""
        await self._set_controls(read_paused=not self.memory_read_paused)

    @rx.event
    async def toggle_memory_write_paused(self) -> None:
        """Запретить/разрешить запись новой памяти."""
        await self._set_controls(write_paused=not self.memory_write_paused)

    @rx.event
    async def set_memory_read_paused(self, value: bool) -> None:
        """Выставить паузу чтения из `rx.switch`.

        Тумблер показывает `checked=~memory_read_paused`, поэтому присылает новое
        состояние «чтение включено»: пауза — обратное значение. Иначе клик по
        включённому тумблеру снова записывал бы «не на паузе».
        """
        await self._set_controls(read_paused=not bool(value))

    @rx.event
    async def set_memory_write_paused(self, value: bool) -> None:
        """Выставить паузу записи из `rx.switch` (см. `set_memory_read_paused`)."""
        await self._set_controls(write_paused=not bool(value))

    @rx.event
    def set_memory_filter(self, value: str | list[str]) -> None:
        """Переключить фильтр списка памяти.

        `rx.tabs` присылает строку, `rx.segmented_control` — `str | list[str]`,
        поэтому список нормализуется до одного значения. Неизвестный вариант
        игнорируется: данные уже загружены, и молчаливая смена фильтра на
        «все» выглядела бы как потеря выбора.
        """
        candidate = normalize_memory_filter(value)
        if candidate is not None:
            self.memory_filter = candidate

    @rx.event
    async def toggle_memory_history(self) -> None:
        """Показать/скрыть исторические записи."""
        self.memory_show_history = not self.memory_show_history
        user_id = await ensure_principal(self)
        if user_id is not None:
            await self._load(get_app_container(), user_id=user_id)

    @rx.event
    async def confirm_memory(self, memory_id: str, revision: str) -> None:
        """Подтвердить кандидата памяти."""
        await self._apply(
            memory_section.confirm,
            memory_id=memory_id,
            revision=revision,
        )

    @rx.event
    async def reject_memory(self, memory_id: str) -> None:
        """Отклонить кандидата памяти."""
        await self._apply(memory_section.reject, memory_id=memory_id)

    @rx.event
    async def toggle_memory_pin(self, memory_id: str, pinned: str) -> None:
        """Закрепить/открепить подтверждённую запись."""
        await self._apply(memory_section.toggle_pin, memory_id=memory_id, pinned=pinned)

    @rx.event
    async def delete_memory(self, memory_id: str) -> None:
        """Удалить запись памяти (мягко, с зачисткой содержимого)."""
        await self._apply(memory_section.delete, memory_id=memory_id)

    @rx.event
    async def forget_all_memory(self, form_data: dict[str, str] | None = None) -> None:
        """Полностью забыть память пользователя после явного подтверждения."""
        await self._apply(memory_section.forget_all, form_data=form_data)

    @rx.event
    async def create_procedure(self, form_data: dict[str, str] | None = None) -> None:
        """Создать procedural-правило (кандидат до подтверждения)."""
        await self._apply(memory_section.create_procedure, form_data=form_data)

    @rx.event
    async def revise_memory(self, form_data: dict[str, str] | None = None) -> None:
        """Исправить значение записи и подтвердить новую ревизию."""
        await self._apply(memory_section.revise, form_data=form_data)

    async def _set_controls(self, *, read_paused: bool | None = None, write_paused: bool | None = None) -> None:
        """Сохранить пользовательские переключатели памяти."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await memory_section.set_controls(
            self,
            container,
            user_id=user_id,
            read_paused=read_paused,
            write_paused=write_paused,
            reload=self._reload(container, user_id),
        )

    async def _apply(self, operation: Callable[..., Awaitable[None]], **kwargs: Any) -> None:
        """Выполнить действие над записью и перечитать список с его сообщением."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        await operation(
            self,
            container,
            user_id=user_id,
            reload=self._reload(container, user_id),
            **kwargs,
        )

    def _reload(self, container: Any, user_id: str) -> Callable[[], Awaitable[None]]:
        """Перечитать раздел, сохранив сообщение о только что выполненном действии."""
        return lambda: self._load(container, user_id=user_id, keep_notice=True)

    async def _load(self, container: Any, *, user_id: str, keep_notice: bool = False) -> None:
        await memory_section.load_memories(self, container, user_id=user_id, keep_notice=keep_notice)
