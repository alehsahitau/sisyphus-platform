"""Момент времени: литеральная локаль, UTC без библиотеки зон, ISO рядом со строкой.

Тесты фиксируют три решения, которые легко откатить незаметно: динамическая
локаль тянет в бандл все локали moment, `tz` тянет `moment-timezone`, а пустое
значение не должно создавать компонент вовсе.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import reflex as rx

from src.application.approvals.dto import Proposal
from src.application.conversations.dto import ConversationShareRecord
from src.application.memory_workspace.ui_queries import MemoryRevisionSummary
from src.application.runs.dto import RunRecord
from src.ui_reflex.components.time import _branch, absolute_title, iso_moment, timestamp
from src.ui_reflex.design.layout import RADII, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.projection import (
    decision_history_view,
    memory_revision_row,
    proposal_queue_view,
    run_view,
    share_link_view,
)
from src.ui_reflex.workspace.state import WorkspaceState

if TYPE_CHECKING:
    import pytest

#: Строковое поле пары для тех представлений, где подпись срока названа иначе.
_PAIRED_TEXT: dict[str, str] = {'expires_at_iso': 'expires_label'}

_NOW = datetime(2026, 11, 15, 13, 30, tzinfo=UTC)
_ISO = '2026-11-15T13:30:00+00:00'
_USER = 'usr_time'


def _nodes(node: Any) -> list[dict[str, Any]]:
    """Плоский список узлов рендера: часть props живёт в ветках `rx.cond`."""
    if not isinstance(node, dict):
        return []
    found = [node]
    for child in node.get('children', []) or []:
        found.extend(_nodes(child))
    for branch in ('true_value', 'false_value'):
        found.extend(_nodes(node.get(branch)))
    return found


def _props(component: Any) -> list[str]:
    """Все props дерева рендера."""
    return [str(prop) for node in _nodes(component.render()) for prop in node.get('props', [])]


def _timestamp_css(component: Any) -> str:
    """CSS-строка текста даты: Radix-пропсы сворачиваются в один `css`."""
    return next(prop for prop in _props(component) if 'fontVariantNumeric' in prop)


def test_iso_moment_uses_literal_locale_in_both_branches() -> None:
    """Локаль — литерал в каждой ветке: динамический Var тянул бы все локали moment."""
    # Act: локаль приходит из состояния, но в props ветки она литеральная.
    props = _props(iso_moment(_ISO, locale_var=WorkspaceState.locale))

    # Assert: обе ветки на месте, каждая со своей литеральной локалью.
    assert 'locale:"ru"' in props
    assert 'locale:"en"' in props
    assert not any('locale:(' in prop for prop in props)


def test_iso_moment_imports_one_locale_module_not_all_of_them() -> None:
    """Импорт локали точечный: `moment/min/locales` (все локали) не подключается."""
    # Act: импорты ветки, как их собирает компилятор (модуль лежит в значении).
    imports = str(_branch(_ISO, locale='ru').add_imports())

    # Assert: русская локаль отдельным модулем, полного набора локалей нет.
    assert 'moment/locale/ru' in imports
    assert 'moment/min/locales' not in imports


def test_iso_moment_renders_in_utc_without_timezone_library() -> None:
    """Часовой пояс — `utc=True`: `tz` подтянул бы `moment-timezone` в бандл."""
    # Arrange
    branch = _branch(_ISO, locale='ru')

    # Act
    props = _props(iso_moment(_ISO, locale_var=WorkspaceState.locale))
    imports = str(branch.add_imports())

    # Assert
    assert 'utc:true' in _props(branch)
    assert props.count('utc:true') == 2
    assert not any(prop.startswith('tz:') for prop in props)
    assert 'moment-timezone' not in imports


def test_iso_moment_formats_follow_server_short_style() -> None:
    """Форматы совпадают с серверным `format_short_datetime`, иначе дата «прыгает»."""
    # Act
    props = _props(iso_moment(_ISO, locale_var=WorkspaceState.locale))

    # Assert
    assert 'format:"DD.MM HH:mm"' in props
    assert 'format:"MMM D, HH:mm"' in props


def test_short_datetime_and_iso_moment_follow_ui_config_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Один источник `config/ui.toml [datetime]` питает и сервер, и props момента."""
    from src.infrastructure.config.app_config import clear_config_cache  # noqa: PLC0415 - сброс кэша env
    from src.ui_reflex.i18n.dates import format_short_datetime  # noqa: PLC0415 - формат с override

    monkeypatch.setenv('SISYPHUS_UI_DATETIME__SHORT_RU', 'DD/MM HH:mm')
    monkeypatch.setenv('SISYPHUS_UI_DATETIME__SHORT_EN', 'D MMM HH:mm')
    clear_config_cache()

    moment_props = _props(iso_moment(_ISO, locale_var=WorkspaceState.locale))

    assert format_short_datetime(_NOW, 'ru') == '15/11 13:30'
    assert format_short_datetime(_NOW, 'en') == '15 Nov 13:30'
    assert 'format:"DD/MM HH:mm"' in moment_props
    assert 'format:"D MMM HH:mm"' in moment_props


def test_iso_moment_without_value_falls_back_to_placeholder() -> None:
    """Пустое ISO остаётся прочерком: `Moment` живёт только в ветке «есть дата»."""
    # Act: значение — обычный `Var`, как в строке списка.
    rendered = iso_moment(WorkspaceState.section, locale_var=WorkspaceState.locale).render()
    placeholders = [str(node['false_value']) for node in _nodes(rendered) if 'false_value' in node]

    # Assert: прочерк закодирован escape-последовательностью `\u2014`.
    assert any('u2014' in text and 'Moment' not in text for text in placeholders)


def test_absolute_title_keeps_server_string() -> None:
    """`title` получает серверную абсолютную строку, а не клиентский формат."""
    # Act
    attributes = absolute_title('15.11 13:30')

    # Assert
    assert attributes == {'title': '15.11 13:30'}


def _proposal() -> Proposal:
    return Proposal(
        proposal_id='p-1',
        run_id='run-1',
        conversation_id='conv-1',
        user_id=_USER,
        profile_id=_USER,
        section='mcp_tool',
        before_text='',
        after_text='{"query": "x"}',
        rationale='r',
        base_version=2,
        proposal_hash='h',
        created_at=_NOW,
        updated_at=_NOW,
        decided_at=_NOW,
    )


def _memory() -> MemoryRevisionSummary:
    return MemoryRevisionSummary(
        revision_id=3,
        parent_revision=2,
        author='user',
        created_at=_NOW,
        is_active=True,
        file_count=2,
        changed_paths=('MEMORY.md',),
    )


def _run() -> RunRecord:
    return RunRecord(
        run_id='run-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id=_USER,
        agent_id='assistant',
        created_at=_NOW,
        finished_at=_NOW,
    )


def _date_views() -> list[dict[str, str]]:
    """По одному представлению каждого вида, где проекция отдаёт дату."""
    return [
        decision_history_view(_proposal()),
        proposal_queue_view(_proposal()),
        memory_revision_row(_memory()),
        run_view(_run()),
        share_link_view(
            ConversationShareRecord(
                share_id='s1',
                conversation_id='conv-1',
                owner_user_id=_USER,
                created_at=_NOW,
                expires_at=_NOW,
            ),
            now=_NOW,
        ),
    ]


def test_every_rendered_moment_has_iso_next_to_the_string() -> None:
    """Проекция отдаёт `{field}_iso` рядом со строкой — иначе компоненту нечего рисовать."""
    # Arrange
    views = _date_views()

    # Act: пары «строка + ISO» в каждом представлении.
    pairs = [(view, key) for view in views for key in view if key.endswith('_iso')]

    # Assert: у каждой пары есть строковое поле, и обе части пусты одновременно.
    assert len(pairs) >= 7
    for view, key in pairs:
        text_key = _PAIRED_TEXT.get(key, key.removesuffix('_iso'))
        assert text_key in view
        assert (view[key] == '') == (view[text_key] == '')


def test_iso_field_is_a_json_primitive() -> None:
    """ISO-поле — обычная строка: состояние Reflex принимает только JSON-примитивы."""
    # Arrange
    view = run_view(_run())

    # Act
    iso_value = view['created_at_iso']

    # Assert
    assert isinstance(iso_value, str)
    assert iso_value == _ISO


def test_component_builder_returns_reflex_component() -> None:
    """Компонент собирается без запущенного приложения."""
    assert isinstance(iso_moment(_ISO, locale_var=WorkspaceState.locale), rx.Component)


def test_timestamp_renders_meta_muted_numeric_nowrap() -> None:
    """Дата — метаданные: одна кегль, приглушённый тон и табличные цифры."""
    # Act
    css = _timestamp_css(timestamp(_ISO, locale_var=WorkspaceState.locale))

    # Assert
    assert f'["fontSize"] : "{TYPE.meta}"' in css
    assert TOKENS.text_muted in css
    assert '["fontVariantNumeric"] : "tabular-nums"' in css
    assert '["whiteSpace"] : "nowrap"' in css


def test_timestamp_subtle_emphasis_changes_tone_not_size() -> None:
    """`emphasis='subtle'` меняет только оттенок: размер остаётся мета-кеглем."""
    # Act
    css = _timestamp_css(timestamp(_ISO, locale_var=WorkspaceState.locale, emphasis='subtle'))

    # Assert
    assert TOKENS.text_subtle in css
    assert TOKENS.text_muted not in css
    assert f'["fontSize"] : "{TYPE.meta}"' in css


def test_timestamp_can_be_span_inside_started_line() -> None:
    """`as_='span'` встраивает дату в начатую строку и не теряет метрики даты.

    Хвост строки («v3 · дата») уже живёт внутри текста: блочный элемент дал бы
    вложенный абзац, который браузер разрывает, и строка разваливалась бы.
    """
    # Act
    props = ' | '.join(_props(timestamp(_ISO, locale_var=WorkspaceState.locale, as_='span')))

    # Assert
    assert 'as:"span"' in props
    assert f'["fontSize"] : "{TYPE.meta}"' in props


def test_timestamp_title_is_full_moment_with_year_and_zone() -> None:
    """`title` — полное значение из момента: год и пояс, а не короткий формат."""
    # Act
    props = _props(timestamp(_ISO, locale_var=WorkspaceState.locale))

    # Assert: обе ветки локали просят клиентский title с годом и UTC.
    titles = [prop for prop in props if prop.startswith('titleFormat:')]
    assert props.count('withTitle:true') == 2
    assert len(titles) == 2
    for title in titles:
        assert 'YYYY' in title
        assert '[UTC]' in title
        # Короткий формат списка не должен попасть в title.
        assert 'DD.MM HH:mm' not in title


def test_timestamp_keeps_moment_in_utc_without_timezone_library() -> None:
    """Обёртка не меняет контракт момента: `utc=True` и никакого `tz`."""
    props = _props(timestamp(_ISO, locale_var=WorkspaceState.locale))

    assert props.count('utc:true') == 2
    assert not any(prop.startswith('tz:') for prop in props)


def test_timestamp_chip_is_a_neutral_surface() -> None:
    """`chip=True` даёт плашку только отдельному блоку даты, а не строке списка."""
    # Act
    props = _props(timestamp(_ISO, locale_var=WorkspaceState.locale, chip=True))
    chip = next(prop for prop in props if 'inline-flex' in prop)

    # Assert
    assert TOKENS.surface_muted_bg in chip
    assert TOKENS.border_default in chip
    assert f'"borderRadius"] : "{RADII.pill}"' in chip


def test_timestamp_without_value_falls_back_to_placeholder() -> None:
    """Пустой ISO остаётся прочерком: у даты нет значения, которое можно показать."""
    # Act
    rendered = timestamp(WorkspaceState.section, locale_var=WorkspaceState.locale).render()
    placeholders = [str(node['false_value']) for node in _nodes(rendered) if 'false_value' in node]

    # Assert
    assert any('u2014' in text and 'Moment' not in text for text in placeholders)


def _ui_source(*parts: str) -> str:
    """Исходник UI-модуля из рабочего дерева: проверка места вызова, а не рендера."""
    return Path(__file__).resolve().parents[3].joinpath('src', 'ui_reflex', *parts).read_text(encoding='utf-8')


def test_visible_dates_go_through_timestamp() -> None:
    """Видимые даты разделов идут через `timestamp`, а не через короткую строку.

    `iso_moment` без обёртки даёт серверную подпись без года, UTC и табличных
    цифр, `absolute_title` — `title` из короткой строки. Оба пути в вёрстке
    оставляют дату неполной, поэтому проверяются по месту вызова.
    """
    modules = (
        ('chat', 'components_panel.py'),
        ('workspace', 'components', 'history.py'),
        ('workspace', 'components', 'memory.py'),
        ('workspace', 'components', 'today.py'),
        ('workspace', 'components', 'settings_tokens.py'),
    )

    # Act / Assert.
    for parts in modules:
        source = _ui_source(*parts)
        assert 'iso_moment(' not in source, f'{"/".join(parts)}: ISO-момент без метрик даты'
        assert 'absolute_title(' not in source, f'{"/".join(parts)}: короткая строка в title'
        assert 'timestamp(' in source, f'{"/".join(parts)}: дата не идёт через timestamp'
