# mypy: disable-error-code="call-arg"
"""Честные состояния: тон уведомления и скелетон первичной загрузки.

Два дефекта, которые здесь закрыты тестами: ошибка и подтверждение рисовались
одной жёлтой плашкой, а раздел во время первичной загрузки показывал «данных
нет». Тон задаётся состоянием, а не догадкой компонента, поэтому проверяется и
само присвоение, и палитра.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

from src.ui_reflex.chat.state import ChatState
from src.ui_reflex.design.badges import notice_tone, tone_pair
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.workspace import llm_state, state as workspace_state
from src.ui_reflex.workspace.components.helpers import _empty_or_skeleton, _notice, _skeleton
from src.ui_reflex.workspace.llm_state import LlmSettingsState
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    import pytest


def _props(node: Any) -> list[str]:
    """Все props дерева рендера."""
    if not isinstance(node, dict):
        return []
    found = [str(prop) for prop in node.get('props', [])]
    for child in node.get('children', []) or []:
        found.extend(_props(child))
    for branch in ('true_value', 'false_value'):
        found.extend(_props(node.get(branch)))
    return found


def test_states_declare_notice_kind_with_info_default() -> None:
    """Тон объявлен в обоих состояниях и не наследуется от текста сообщения."""
    # Act
    workspace = _workspace()
    chat = ChatState(_reflex_internal_init=True, init_substates=False)

    # Assert
    assert workspace.notice_kind == 'info'
    assert chat.notice_kind == 'info'


def test_notify_sets_text_and_tone_together() -> None:
    """Одно присвоение задаёт и текст, и тон: иначе тон отстаёт от сообщения."""
    # Arrange
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)

    # Act
    state._notify('Не удалось сохранить', 'error')

    # Assert
    assert state.notice == 'Не удалось сохранить'
    assert state.notice_kind == 'error'


def test_notify_with_empty_text_keeps_previous_tone() -> None:
    """Сброс сообщения не переключает палитру следующего: её задаст новый вызов."""
    # Arrange
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state._notify('Готово', 'success')

    # Act
    state._notify('', 'info')

    # Assert
    assert state.notice == ''
    assert state.notice_kind == 'success'


def test_set_notice_does_not_overwrite_specific_message() -> None:
    """Результат решения остаётся, даже если следом пришёл общий отказ загрузки."""
    # Arrange
    state = WorkspaceState(_reflex_internal_init=True, init_substates=False)
    state._notify('Правка применена', 'success')

    # Act
    state._set_notice('Не удалось прочитать очередь')

    # Assert
    assert state.notice == 'Правка применена'
    assert state.notice_kind == 'success'


def test_notice_tone_maps_kinds_to_token_pairs() -> None:
    """Ошибка — красная пара, подтверждение — зелёная, информация — янтарная."""
    # Act / Assert
    assert tone_pair(notice_tone('error')) == (TOKENS.danger_bg, TOKENS.danger_text)
    assert tone_pair(notice_tone('success')) == (TOKENS.success_bg, TOKENS.success_text)
    assert tone_pair(notice_tone('info')) == (TOKENS.notice_bg, TOKENS.warning_text)


def test_notice_kind_from_state_resolves_all_three_tones_in_client() -> None:
    """Тон из состояния разрешается на клиенте, а не на сервере."""
    # Act
    expression = str(notice_tone(WorkspaceState.notice_kind))

    # Assert
    assert 'danger' in expression
    assert 'success' in expression
    assert 'warning' in expression


def test_notice_uses_callout_with_token_colors() -> None:
    """Плашка — структура `callout` с явной заливкой, а не палитрой Radix."""
    # Act
    rendered = _notice().render()
    markup = ' '.join(_props(rendered))

    # Assert: палитра Radix отключена (`gray`), фон и текст идут из токенов.
    assert 'RadixThemesCallout.Root' in str(rendered)
    assert 'color:"gray"' in markup
    assert '--sis-danger-bg' in markup
    assert '--sis-success-bg' in markup
    assert '--sis-notice-bg' in markup


def test_skeleton_is_announced_as_loading_not_as_empty() -> None:
    """Скелетон сообщает «загружается», а не «ничего нет»."""
    # Act
    markup = ' '.join(_props(_skeleton().render()))

    # Assert
    assert 'data-skeleton' in markup
    assert 'aria-busy' in markup
    assert 'РаdxThemesSkeleton' not in markup
    assert 'RadixThemesSkeleton' in str(_skeleton().render())


def test_empty_branch_shows_skeleton_only_while_loading() -> None:
    """Условие скелетона — `loading`: пустой ответ остаётся пустым состоянием."""
    # Act
    rendered = _empty_or_skeleton('пусто').render()

    # Assert
    assert 'loading' in str(rendered.get('children', [{}])[0].get('cond_state', ''))


def _workspace() -> WorkspaceState:
    return WorkspaceState(_reflex_internal_init=True, init_substates=False)


async def test_primary_load_yields_a_frame_before_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Первый кадр уходит клиенту до чтения БД — иначе скелетон не виден."""
    # Arrange
    state = _workspace()
    seen: list[bool] = []

    async def _load_impl(_self: Any) -> None:
        seen.append(_self.loading)

    monkeypatch.setattr(WorkspaceState, '_on_load_impl', _load_impl)
    frames: list[None] = []
    loading_in_frame: list[bool] = []

    # Act: снять состояние на каждом кадре загрузки.
    async for frame in state._primary_load():
        frames.append(frame)
        loading_in_frame.append(state.loading)

    # Assert: первый кадр пришёл до чтения ДБ, после завершения флаг снят.
    assert frames == [None]
    assert loading_in_frame == [True]
    assert seen == [True]
    assert state.loading is False


#: Модули, которые публикуют `notice` в состояние экрана.
_NOTICE_SOURCES = (
    Path('src/ui_reflex/workspace/state.py'),
    Path('src/ui_reflex/chat/state.py'),
)


def test_every_notice_assignment_sets_the_tone() -> None:
    """Прямое присвоение `notice` обошло бы тон и вернуло бы общую жёлтую плашку.

    Контракт один: текст и тон меняются вместе, поэтому присваивание живёт
    только в `_notify`/`_set_notice`, а не в двадцати ветках обработчиков.
    """
    for path in _NOTICE_SOURCES:
        source = path.read_text(encoding='utf-8')
        # Единственное прямое присвоение — тело самого `_notify`; остальные места
        # обязаны идти через него, иначе тон разъезжается с текстом.
        direct = [
            line.strip()
            for line in source.splitlines()
            if line.lstrip().startswith('self.notice = ') and line.strip() != 'self.notice = text'
        ]
        assert direct == [], f'{path}: {direct}'


async def test_provider_probe_yields_busy_frame_before_the_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Проверка ключа показывает индикатор на своей кнопке до сетевого probe."""
    # Arrange
    state = LlmSettingsState(_reflex_internal_init=True, init_substates=False)
    seen: list[str] = []

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return 'usr_loading'

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    async def _probe(_self: Any, _container: Any, *, user_id: str, provider_id: str) -> None:
        del user_id
        seen.append(state.llm_testing)
        seen.append(provider_id)

    monkeypatch.setattr(LlmSettingsState, 'get_state', _get_state)
    monkeypatch.setattr(llm_state, 'get_app_container', object)
    monkeypatch.setattr(llm_state.settings_section, 'test_key', _probe)

    # Act
    frames = [state.llm_testing async for _ in state.test_llm_key('p1')]

    # Assert
    assert frames == ['p1']
    assert seen == ['p1', 'p1']
    assert state.llm_testing == ''


async def test_primary_load_clears_notifications_skeleton_on_runtime_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбой инициализации рантайма не оставляет колокольчик в вечном скелетоне."""

    class _Notifications:
        loading = True
        locale = 'ru'

        def loading_frame(self, locale: str) -> None:
            self.locale = locale
            self.loading = True

        def reset_content(self) -> None:
            self.loading = False

    notifications = _Notifications()
    state = _workspace()

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return notifications

    async def _principal(_self: Any) -> str:
        return 'usr-1'

    class _Container:
        async def ensure_runtime_ready(self, **_kwargs: Any) -> None:
            raise RuntimeError('runtime down')

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)
    monkeypatch.setattr(WorkspaceState, '_principal', _principal)
    monkeypatch.setattr(workspace_state, 'get_app_container', _Container)

    async for _frame in state._primary_load():
        pass

    assert notifications.loading is False
