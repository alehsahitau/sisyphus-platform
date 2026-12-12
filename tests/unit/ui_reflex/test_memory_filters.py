# mypy: disable-error-code="call-arg,operator,unused-ignore"
"""Память: фильтр списка, тумблеры чтения/записи и блокировка подтверждения.

Проверки фиксируют три контракта кластера: фильтр — производная от уже
загруженного списка и не теряет записи; `rx.switch` присылает точное значение,
а не «переключи»; на паузе записи подтверждение недоступно и причина видна.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from typing import Any

import pytest

from src.ui_reflex.workspace.components.memory import (
    _memory_card,
    _memory_content,
    _memory_controls,
    _memory_status_tone,
)
from src.ui_reflex.workspace.memory_state import MemoryState

_USER = 'usr_memory_owner'
_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _memory() -> MemoryState:
    return MemoryState(_reflex_internal_init=True, init_substates=False)


def _item(memory_id: str, *, candidate: bool = False, historical: bool = False) -> dict[str, str]:
    """Запись в том виде, в каком её отдаёт `memory_view`."""
    return {
        'memory_id': memory_id,
        'logical_id': memory_id,
        'revision': '1',
        'kind': 'semantic',
        'kind_label': 'предпочтение',
        'content': f'запись {memory_id}',
        'value_text': f'значение {memory_id}',
        'slot_key': '',
        'status': 'candidate' if candidate else ('superseded' if historical else 'active'),
        'status_label': 'на подтверждении' if candidate else ('история' if historical else 'применяется'),
        'confirmation': 'pending' if candidate else 'confirmed',
        'scope': 'user:u1',
        'origin': 'conversation',
        'is_pinned': '0',
        'is_candidate': '1' if candidate else '0',
        'is_historical': '1' if historical else '0',
        'observed_at': '15.11 06:00',
        'observed_at_iso': '2026-11-15T06:00:00+00:00',
        'valid_from': '',
        'valid_from_iso': '',
        'valid_to': '',
        'valid_to_iso': '',
        'source_ref': '',
        'source_refs_text': 'Разговор от 15 ноября',
    }


def _markup(component: Any) -> str:
    """Плоское дерево компонента: строки, `Var`-выражения и props."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)
        elif isinstance(node, str):
            chunks.append(node)
        else:
            expression = getattr(node, '_js_expr', None)
            chunks.append(str(expression) if expression is not None else str(node))

    walk(component.render())
    return _UNICODE_ESCAPE.sub(lambda match: chr(int(match.group(1), 16)), '\n'.join(chunks))


# --- Фильтр ----------------------------------------------------------------


def test_all_filter_keeps_candidates_accepted_and_history() -> None:
    """`all` = кандидаты + подтверждённые + история; список-источник не меняется."""
    # Arrange
    state = _memory()
    state.memories = [
        _item('cand-1', candidate=True),
        _item('accepted-1'),
        _item('history-1', historical=True),
    ]
    state.memory_filter = 'all'
    before = [dict(item) for item in state.memories]

    # Act
    filtered = state.filtered_memories

    # Assert
    assert [item['memory_id'] for item in filtered] == ['cand-1', 'accepted-1', 'history-1']
    assert state.has_filtered_memories is True
    assert state.memories == before
    assert filtered is not state.memories


def test_filtered_list_is_a_copy_not_the_source() -> None:
    """Изменение результата не дописывает запись в `memories`."""
    # Arrange
    state = _memory()
    state.memories = [_item('accepted-1')]
    state.memory_filter = 'all'

    # Act
    state.filtered_memories.append(_item('foreign-1'))

    # Assert
    assert [item['memory_id'] for item in state.memories] == ['accepted-1']


def test_candidates_filter_shows_only_candidates() -> None:
    """Фильтр «На подтверждение» не показывает принятое и историю."""
    # Arrange
    state = _memory()
    state.memories = [
        _item('cand-1', candidate=True),
        _item('accepted-1'),
        _item('history-1', historical=True),
    ]
    state.memory_filter = 'candidates'

    # Act / Assert
    assert [item['memory_id'] for item in state.filtered_memories] == ['cand-1']


def test_accepted_filter_excludes_history() -> None:
    """«Подтверждённые» — текущие записи: прошлые ревизии живут в `all` и истории."""
    # Arrange
    state = _memory()
    state.memories = [
        _item('cand-1', candidate=True),
        _item('accepted-1'),
        _item('history-1', historical=True),
    ]
    state.memory_filter = 'accepted'

    # Act / Assert
    assert [item['memory_id'] for item in state.filtered_memories] == ['accepted-1']


def test_all_filter_is_the_union_of_the_other_filters() -> None:
    """Ни одна запись не теряется между фильтрами."""
    # Arrange
    state = _memory()
    state.memories = [
        _item('cand-1', candidate=True),
        _item('accepted-1'),
        _item('history-1', historical=True),
    ]

    # Act
    state.memory_filter = 'candidates'
    candidates = {item['memory_id'] for item in state.filtered_memories}
    state.memory_filter = 'accepted'
    accepted = {item['memory_id'] for item in state.filtered_memories}
    state.memory_filter = 'all'
    everything = {item['memory_id'] for item in state.filtered_memories}

    # Assert
    assert everything == candidates | accepted | {'history-1'}


def test_empty_filtered_list_reports_no_records() -> None:
    """Пустой фильтр даёт явный флаг, а не истинный в JS пустой список."""
    # Arrange
    state = _memory()
    state.memories = [_item('accepted-1')]
    state.memory_filter = 'candidates'

    # Act / Assert
    assert state.filtered_memories == []
    assert state.has_filtered_memories is False


@pytest.mark.parametrize('value', ['candidates', ['candidates']])
def test_set_memory_filter_accepts_string_and_list(value: str | list[str]) -> None:
    """Вкладки присылают строку, сегменты — `str | list[str]`."""
    # Arrange
    state = _memory()

    # Act
    state.set_memory_filter(value)

    # Assert
    assert state.memory_filter == 'candidates'


@pytest.mark.parametrize('value', ['bogus', [], ['bogus']])
def test_set_memory_filter_ignores_unknown_value(value: str | list[str]) -> None:
    """Неизвестный вариант не сбрасывает выбор владельца на «все»."""
    # Arrange
    state = _memory()
    state.memory_filter = 'accepted'

    # Act
    state.set_memory_filter(value)

    # Assert
    assert state.memory_filter == 'accepted'


# --- Тумблеры --------------------------------------------------------------


class _MemoryService:
    """Фейк памяти: запоминает `set_controls` и возвращает сохранённое состояние."""

    def __init__(self) -> None:
        self.commands: list[Any] = []

    async def set_controls(self, command: Any) -> Any:
        self.commands.append(command)
        return SimpleNamespace(read_paused=command.read_paused, write_paused=command.write_paused)


def _wire_controls(monkeypatch: pytest.MonkeyPatch) -> _MemoryService:
    """Подменить principal, контейнер и перечитывание списка."""
    service = _MemoryService()

    class _Principal:
        locale = 'ru'

        async def ensure_valid(self) -> str:
            return _USER

    async def _get_state(_self: Any, _cls: Any) -> Any:
        return _Principal()

    async def _noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(MemoryState, 'get_state', _get_state)
    monkeypatch.setattr(MemoryState, '_load', _noop)
    monkeypatch.setattr(
        'src.ui_reflex.workspace.memory_state.get_app_container',
        lambda: SimpleNamespace(memory_service=service),
    )
    return service


async def test_set_memory_read_paused_sets_and_clears_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """Снятый тумблер (`False`) ставит паузу, возвращённый (`True`) снимает её."""
    # Arrange
    state = _memory()
    state.memory_read_paused = False
    service = _wire_controls(monkeypatch)

    # Act
    await state.set_memory_read_paused(False)
    paused = state.memory_read_paused
    await state.set_memory_read_paused(True)

    # Assert
    assert paused is True
    assert state.memory_read_paused is False
    assert [bool(command.read_paused) for command in service.commands] == [True, False]


async def test_set_memory_write_paused_keeps_read_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """Тумблер записи не переключает чтение: состояния независимы."""
    # Arrange
    state = _memory()
    state.memory_read_paused = True
    state.memory_write_paused = False
    service = _wire_controls(monkeypatch)

    # Act
    await state.set_memory_write_paused(False)

    # Assert
    assert state.memory_write_paused is True
    assert state.memory_read_paused is True
    assert service.commands[-1].write_paused is True
    assert service.commands[-1].read_paused is True


def test_controls_render_native_switches_with_permanent_label() -> None:
    """Подпись постоянная, статус отдельный, `role=switch` даёт Radix, а не мы."""
    # Act
    markup = _markup(_memory_controls())

    # Assert
    assert 'workspace.memory.read_label' in markup
    assert 'workspace.memory.write_label' in markup
    assert 'workspace.memory.read_on' in markup
    assert 'workspace.memory.read_paused' in markup
    assert 'workspace.memory.read_disabled' in markup
    assert 'workspace.memory.write_on' in markup
    assert 'workspace.memory.write_paused' in markup
    assert '"data-memory-switch":"read"' in markup
    assert '"data-memory-switch":"write"' in markup
    assert 'Switch' in markup
    assert 'set_memory_read_paused' in markup
    assert 'set_memory_write_paused' in markup
    # Свой `role` не дублируется: его рендерит Radix Switch.
    assert 'role:"switch"' not in markup


# --- Карточка и блокировка подтверждения -----------------------------------


def test_status_tone_marks_candidate_as_warning_and_confirmed_as_success() -> None:
    """Кандидат — предупреждение, подтверждённая запись — успех: разные роли цвета."""
    # Act / Assert
    assert _memory_status_tone('1') == 'warning'
    assert _memory_status_tone('0') == 'success'


def test_confirmed_card_uses_success_status() -> None:
    """Подтверждённая запись отличается статусом, а не формой карточки."""
    # Act
    markup = _markup(_memory_card(_item('accepted-1')))

    # Assert
    assert 'применяется' in markup
    assert '--sis-success-bg' in markup


def _title_formats(markup: str) -> list[str]:
    """Форматы полного `title` из обеих веток локали."""
    return re.findall(r'titleFormat:"([^"]+)"', markup)


def test_card_date_is_a_timestamp_with_full_title_and_numeric_figures() -> None:
    """Дата карточки — общий `timestamp`: полный title с годом и UTC, табличные цифры.

    Короткая серверная строка без года не даёт понять, когда запись появилась;
    табличные цифры держат ширину соседних дат одинаковой.
    """
    # Act
    markup = _markup(_memory_card(_item('accepted-1')))
    formats = _title_formats(markup)

    # Assert
    assert '"fontVariantNumeric"] : "tabular-nums"' in markup
    assert '"whiteSpace"] : "nowrap"' in markup
    assert markup.count('withTitle:true') == 2
    assert len(formats) == 2
    assert all('YYYY' in title_format and '[UTC]' in title_format for title_format in formats)


def test_card_content_wraps_instead_of_widening_the_column() -> None:
    """Длинное значение без пробелов переносится, а не задаёт ширину карточке.

    Иначе одно длинное слово (URL, идентификатор) выносит карточку за колонку и
    возвращает горизонтальный скролл всему разделу.
    """
    # Act
    markup = _markup(_memory_card(_item('accepted-1')))

    # Assert: и значение, и ссылки на источники переносятся по любому символу.
    assert markup.count('"overflowWrap"] : "anywhere"') == 2
    assert '"minWidth"] : "0"' in markup


def test_candidate_card_warns_and_blocks_confirm_on_write_pause() -> None:
    """Кандидат — предупреждение; подтверждение получает `disabled` от паузы записи."""
    # Act
    markup = _markup(_memory_card(_item('cand-1', candidate=True)))

    # Assert
    assert 'на подтверждении' in markup
    assert '--sis-notice-bg' in markup
    assert 'disabled' in markup
    assert 'memory_write_paused' in markup


def test_write_pause_explains_itself_near_candidates() -> None:
    """Причина блокировки видна рядом с кандидатами, а не после отказа сервера."""
    # Act
    markup = _markup(_memory_content())

    # Assert
    assert 'workspace.memory.write_paused_notice' in markup
    assert 'memory_write_paused' in markup


# --- Экран -----------------------------------------------------------------


def test_memory_screen_has_page_head_and_controlled_filters() -> None:
    """Шапка раздела и оба фильтра управляются одним `memory_filter`."""
    # Act
    markup = _markup(_memory_content())

    # Assert
    assert 'workspace.memory.eyebrow' in markup
    assert 'workspace.memory.headline' in markup
    assert 'workspace.memory.filter_all' in markup
    assert 'workspace.memory.filter_candidates' in markup
    assert 'workspace.memory.filter_accepted' in markup
    assert 'workspace.memory.filters_label' in markup
    assert 'memory_filter' in markup
    assert 'set_memory_filter' in markup
    # Вертикальные вкладки широкого экрана и сегменты узкого.
    assert 'vertical' in markup
    assert 'SegmentedControl' in markup


def test_candidates_block_precedes_confirmed_block() -> None:
    """Кандидаты идут сверху, подтверждённые — ниже, каждый своим блоком."""
    # Act
    markup = _markup(_memory_content())

    # Assert
    assert markup.index('workspace.memory.filter_candidates') < markup.index('workspace.memory.filter_accepted')


def test_narrow_memory_grid_lets_children_shrink() -> None:
    """Узкая колонка сжимается: у `1fr` минимум `auto`, и дети задавали ширину.

    Фильтры и список живут в одной колонке грида; если минимум колонки равен
    `auto`, неразрывный ребёнок (сегменты фильтра) растягивает секцию шире
    экрана, и `main` получает горизонтальный скролл.
    """
    # Act
    markup = _markup(_memory_content())

    # Assert: обе раскладки — `minmax(0, 1fr)`, а не `1fr`.
    assert markup.count('minmax(0, 1fr)') == 2
    # Сегменты прокручиваются внутри своего блока, а не тянут колонку.
    assert '"minWidth"] : "0", ["overflowX"] : "auto"' in markup


def test_history_toggle_stays_outside_filters() -> None:
    """История — отдельный переключатель, а не четвёртый фильтр."""
    # Act
    filters_markup = _markup(_memory_controls())

    # Assert
    assert 'memory_history_label_rx_state_' in filters_markup
    assert 'toggle_memory_history' in filters_markup


def test_memory_screen_declares_region_label_without_counters() -> None:
    """Раздел не показывает счётчиков и процентов: только реальные записи."""
    # Act
    markup = _markup(_memory_content())

    # Assert
    assert 'workspace.memory.title' in markup
    assert 'workspace.memory.candidates_badge' not in markup
