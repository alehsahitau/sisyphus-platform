"""Состояние раздела «Цели»: карточки, форма делегирования и решения.

Экран читает прикладные запросы и сценарии через `sections/goals.py`;
навигация и владелец маршрута — `WorkspaceState`, поэтому опрос читает
текущий раздел у соседнего состояния.
"""

from __future__ import annotations

from collections.abc import AsyncIterator  # noqa: TC003 - Reflex резолвит аннотации в рантайме
from typing import Any

import reflex as rx

from src.application.identity.user_locale import DEFAULT_LOCALE
from src.bootstrap import get_app_container
from src.ui_reflex.runtime import notify_runtime
from src.ui_reflex.workspace.sections.goals import (
    create_goal as create_goal_section,
    decide_goal as decide_goal_section,
    load_goals as load_goals_section,
    start_goal as start_goal_section,
    stop_goal as stop_goal_section,
)
from src.ui_reflex.workspace.support import ensure_principal, ensure_principal_and_role

__all__ = ['GoalsState']


class GoalsState(rx.State):
    """Цели владельца: только JSON-примитивы для карточек."""

    #: Язык интерфейса из подтверждённой сессии — зеркало для read-моделей.
    locale: str = DEFAULT_LOCALE
    goals: list[dict[str, str]] = []  # noqa: RUF012 - class-level state Reflex
    goals_loading: bool = False
    goal_title: str = ''
    goal_contract: str = ''
    #: Шаги многошаговой цели: по одному в строке; пусто — один запуск.
    goal_steps: str = ''
    goal_notice: str = ''
    goal_notice_kind: str = 'info'
    #: Идёт действие по конкретной цели: кнопки этой карточки блокируются.
    goal_action_id: str = ''
    #: Активный LISTEN/NOTIFY: опрос становится редкой сверкой, будит событие.
    notify_active: bool = False
    notify_poll_ms: int = 12_000

    @rx.var
    def has_goals(self) -> bool:
        """Есть ли цели для списка."""
        return bool(self.goals)

    @rx.var
    def can_create_goal(self) -> bool:
        """Форма заполнена: пустая карточка не создаёт цель."""
        return bool(self.goal_title.strip()) and bool(self.goal_contract.strip())

    async def load_section_data(self, container: Any, *, user_id: str) -> None:
        """Plain-метод для оркестратора `_load_section('goals')`."""
        notify_runtime.sync_poll_state(self)
        await load_goals_section(self, container, user_id=user_id)

    @rx.event
    async def load_goals(self) -> None:
        """Перечитать список целей."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await self._load(user_id)

    @rx.event
    async def poll_goals(self) -> None:
        """Обновить карточки целей, пока открыт раздел."""
        notify_runtime.sync_poll_state(self)
        await self._refresh_active_section(force=True)

    @rx.event(background=True)
    async def on_notify_wake(self) -> None:
        """Перечитать цели по сигналу LISTEN/NOTIFY, только пока открыт раздел."""
        notify_runtime.sync_poll_state(self)
        await self._refresh_active_section(force=False)

    async def _refresh_active_section(self, *, force: bool) -> None:
        """Общая часть опроса и пробуждения: не трогает закрытый раздел."""
        from src.ui_reflex.workspace.state import WorkspaceState  # noqa: PLC0415 - разрыв цикла импортов

        try:
            workspace: Any = await self.get_state(WorkspaceState)
        except Exception:  # noqa: BLE001 - вне event-контекста опрос не нужен
            return
        if str(getattr(workspace, 'section', '')) != 'goals':
            return
        if not force and self.goal_action_id:
            return
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        await self._load(user_id)

    @rx.event
    def set_goal_title(self, value: str) -> None:
        """Обновить название цели в форме."""
        self.goal_title = str(value or '')

    @rx.event
    def set_goal_contract(self, value: str) -> None:
        """Обновить контракт результата в форме."""
        self.goal_contract = str(value or '')

    @rx.event
    def set_goal_steps(self, value: str) -> None:
        """Обновить шаги плана в форме."""
        self.goal_steps = str(value or '')

    @rx.event
    async def create_goal(self) -> None:
        """Создать карточку цели из формы и обновить список."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        container = get_app_container()
        if await create_goal_section(self, container, user_id=user_id):
            await self._load(user_id)

    @rx.event
    async def start_goal(self, goal_id: str) -> AsyncIterator[None]:
        """Запустить цель: кадр блокировки кнопки, затем дочерний запуск."""
        user_id, user_role = await ensure_principal_and_role(self)
        if user_id is None:
            return
        target = str(goal_id or '').strip()
        self.goal_action_id = target
        yield
        try:
            await start_goal_section(
                self,
                get_app_container(),
                user_id=user_id,
                user_role=user_role,
                goal_id=target,
            )
        finally:
            self.goal_action_id = ''
        await self._load(user_id)

    @rx.event
    async def accept_goal(self, goal_id: str) -> AsyncIterator[None]:
        """Принять результат цели."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        target = str(goal_id or '').strip()
        self.goal_action_id = target
        yield
        try:
            await decide_goal_section(
                self,
                get_app_container(),
                user_id=user_id,
                goal_id=target,
                accept=True,
            )
        finally:
            self.goal_action_id = ''
        await self._load(user_id)

    @rx.event
    async def reject_goal(self, goal_id: str) -> AsyncIterator[None]:
        """Отклонить результат цели с машинной причиной."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        target = str(goal_id or '').strip()
        self.goal_action_id = target
        yield
        try:
            await decide_goal_section(
                self,
                get_app_container(),
                user_id=user_id,
                goal_id=target,
                accept=False,
                reason='rejected_by_user',
            )
        finally:
            self.goal_action_id = ''
        await self._load(user_id)

    @rx.event
    async def cancel_goal(self, goal_id: str) -> AsyncIterator[None]:
        """Отменить цель и остановить её запуск."""
        user_id = await ensure_principal(self)
        if user_id is None:
            return
        target = str(goal_id or '').strip()
        self.goal_action_id = target
        yield
        try:
            await stop_goal_section(self, get_app_container(), user_id=user_id, goal_id=target)
        finally:
            self.goal_action_id = ''
        await self._load(user_id)

    async def _load(self, user_id: str) -> None:
        await load_goals_section(self, get_app_container(), user_id=user_id)

    def reset_content(self) -> None:
        """Сбросить цели при смене/утрате principal."""
        self.goals = []
        self.goals_loading = False
        self.goal_title = ''
        self.goal_contract = ''
        self.goal_steps = ''
        self.goal_notice = ''
        self.goal_notice_kind = 'info'
        self.goal_action_id = ''
        self.notify_active = False
        self.notify_poll_ms = 12_000

    def clear_notice(self) -> None:
        """Уход из раздела не показывает прошлое сообщение как состояние."""
        self.goal_notice = ''
        self.goal_notice_kind = 'info'
