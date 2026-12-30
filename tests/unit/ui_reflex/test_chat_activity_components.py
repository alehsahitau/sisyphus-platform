"""Компоненты ленты шагов: сводка без карточки, превью по видам и подсказка очереди."""

from __future__ import annotations

import inspect
import re
from typing import Any

import pytest

from src.ui_reflex.chat.components_activity import (
    _activity_details,
    _activity_preview,
    _activity_row,
    _activity_single_item,
    _steps_group,
    _steps_group_style,
    subagent_card,
)
from src.ui_reflex.chat.composer import _queue_notice, composer_card
from src.ui_reflex.chat.state import ChatState

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: Any) -> str:
    """Плоское дерево компонента с декодированными строками."""
    chunks: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == 'props' and isinstance(value, (list, tuple)):
                    chunks.extend(str(item) for item in value)
                else:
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


def _cond_pairs(node: Any) -> list[tuple[str, str, str]]:
    """Условные узлы рендера: выражение, true-ветка и false-ветка строками."""
    pairs: list[tuple[str, str, str]] = []
    if isinstance(node, dict):
        if 'cond_state' in node:
            true_value = _UNICODE_ESCAPE.sub(
                lambda match: chr(int(match.group(1), 16)),
                str(node.get('true_value')),
            )
            false_value = _UNICODE_ESCAPE.sub(
                lambda match: chr(int(match.group(1), 16)),
                str(node.get('false_value')),
            )
            pairs.append((str(node['cond_state']), true_value, false_value))
        for value in node.values():
            pairs.extend(_cond_pairs(value))
    elif isinstance(node, (list, tuple)):
        for value in node:
            pairs.extend(_cond_pairs(value))
    return pairs


def _row(**overrides: Any) -> dict[str, Any]:
    """Строка шага по контракту проекции."""
    base: dict[str, Any] = {
        'row_id': 'c1',
        'run_id': 'run-1',
        'tool': 'search_memory',
        'kind': 'memory',
        'label': 'Поиск в памяти',
        'status': 'ok',
        'status_label': 'готово',
        'detail': '',
        'duration': '0,4 с',
        'attempts': '1',
        'attempts_label': 'попыток: 1',
        'scope': 'root',
        'affects': 'memory',
        'args_preview': '{"query":"скрытый запрос"}',
        'result_preview': '{"status":"ok","data":{"snapshot_id":"s1"}}',
        'args_truncated': '0',
        'result_truncated': '0',
        'preview_kind': 'none',
        'preview_title': '',
        'preview_subtitle': '',
        'preview_quote': '',
        'preview_source': '',
        'preview_items': [],
        'preview_truncated': '0',
        'preview_line': '',
        'preview_version': '',
        'has_details': '1',
        'show_affects': '0',
        'subagent_kind': 'default',
        'is_subagent': '0',
        'content': '',
        'reasoning': '',
        'reasoning_collapsed': '1',
        'card_status': '',
        'card_status_label': '',
        'subagent': '',
    }
    return {**base, **overrides}


def _group(**overrides: Any) -> dict[str, Any]:
    """Элемент ленты «группа шагов» по контракту проекции."""
    base: dict[str, Any] = {
        'kind': 'steps',
        'run_id': 'run-steps',
        'summary': 'Поиск в памяти',
        'summary_short': 'Поиск в памяти',
        'severity': 'ok',
        'hidden_label': '',
        'active': '0',
        'single': '0',
        'summary_kind': 'memory',
        'has_details': '1',
        'sample_label': '',
        'problems_note': '',
    }
    return {**base, **overrides}


def test_steps_group_has_no_card_chrome_and_touch_sized_row() -> None:
    """Закрытая сводка без белой карточки/рамки; строка 44/40 px."""
    source = inspect.getsource(_steps_group)

    assert 'surface_card' not in source
    assert 'rx.card(' not in source
    assert 'border=' not in source
    markup = _markup(_steps_group(_group()))
    assert 'var(--sis-surface-card)' not in markup
    assert '["minHeight"] : "44px"' in markup
    assert '["minHeight"] : "40px"' in markup
    assert 'var(--sis-surface-muted-bg)' in _markup(_steps_group_style())
    assert 'data-activity-group' in markup


def test_steps_group_without_details_is_static_without_chevron() -> None:
    """Если раскрывать нечего — статическая строка без `<details>` и шеврона."""
    markup = _markup(_steps_group(_group(has_details='0')))

    assert '"data-activity":"true"' in markup
    assert '"data-run-id":"run-steps"' in markup
    assert 'LucideChevronDown' not in markup
    assert 'data-activity-group' not in markup
    assert 'activity-details-run-steps' not in markup


def test_steps_group_focus_and_motion_css_covers_whole_row() -> None:
    """Фокус на всей строке, hover только у строки, height не анимируется."""
    css = _markup(_steps_group_style())

    for marker in (
        'list-style:none',
        '::-webkit-details-marker',
        'transform:rotate(180deg)',
        ':focus-visible',
        'outline:2px solid var(--sis-focus-ring)',
        'outline-offset:2px',
        'var(--sis-surface-muted-bg)',
        'prefers-reduced-motion: reduce',
        'transition:none',
    ):
        assert marker in css, marker
    assert 'transition:height' not in css
    assert 'max-height' not in css


@pytest.mark.parametrize(
    ('severity', 'summary_kind', 'expected', 'absent'),
    [
        ('ok', 'memory', 'LucideBrain', 'LucideCheck'),
        ('ok', 'document', 'LucideFileText', 'LucideCheck'),
        ('ok', 'page', 'LucideGlobe', 'LucideCheck'),
        ('ok', 'subagent', 'LucideUserRound', 'LucideCheck'),
        ('ok', 'generic', 'LucideRoute', 'LucideCheck'),
        ('error', 'memory', 'LucideCircleAlert', 'LucideBrain'),
        ('warn', 'memory', 'LucideTriangleAlert', 'LucideBrain'),
        ('wait', 'memory', 'LucideHand', 'LucideBrain'),
        ('unknown', 'memory', 'LucideCircleHelp', 'LucideBrain'),
    ],
)
def test_steps_group_icon_matches_severity_or_summary_kind(
    severity: str,
    summary_kind: str,
    expected: str,
    absent: str,
) -> None:
    """Успех показывает тип действия без галочки; проблема — знак состояния."""
    markup = _markup(_steps_group(_group(severity=severity, summary_kind=summary_kind, has_details='0')))

    assert expected in markup
    assert absent not in markup


def test_steps_group_running_icon_has_motion_and_static_mark() -> None:
    """Текущая группа показывает спиннер и статичную точку для reduced-motion."""
    markup = _markup(_steps_group(_group(severity='running', has_details='0')))

    assert 'activity-motion' in markup
    assert 'LucideCircleDot' in markup


@pytest.mark.parametrize(
    ('status', 'expected', 'absent'),
    [
        ('ok', 'LucideBrain', 'LucideCircleAlert'),
        ('empty', 'LucideBrain', 'LucideCircleAlert'),
        ('error', 'LucideCircleAlert', 'LucideBrain'),
        ('wait', 'LucideHand', 'LucideBrain'),
        ('cancelled', 'LucideCircleStop', 'LucideBrain'),
        ('unknown', 'LucideCircleHelp', 'LucideBrain'),
    ],
)
def test_row_icon_is_one_kind_or_state_mark(status: str, expected: str, absent: str) -> None:
    """Строка не рисует частокол: тип на успехе, знак состояния на проблеме."""
    markup = _markup(_activity_row(_row(status=status, has_details='0', detail='причина')))

    assert expected in markup
    assert absent not in markup
    if status in {'ok', 'empty'}:
        assert 'LucideCheck' not in markup


def test_row_shows_preview_line_without_service_fields() -> None:
    """Вторая строка обзора — безопасное превью, а не время, попытки или JSON."""
    markup = _markup(_activity_row(_row(preview_line='Запуск платёжного сервиса')))

    assert 'Запуск платёжного сервиса' in markup
    for hidden in ('готово', '0,4 с', 'попыток: 1', 'скрытый запрос', 'snapshot_id'):
        assert hidden not in markup, hidden
    assert '<pre' not in markup
    assert 'FONT_MONO' not in markup
    assert 'monospace' not in markup
    assert '"data-step-row":"true"' in markup


def test_memory_preview_has_quote_items_source_and_truncation_mark() -> None:
    """Память: пункты label+text, цитата на мягкой подложке и пометка усечения."""
    item = _row(
        preview_kind='memory',
        preview_quote='Координировал запуск платёжного сервиса',
        preview_source='Из памяти',
        preview_items=[{'label': 'Запуск сервиса', 'text': 'Координировал запуск с командой'}],
        preview_truncated='1',
        has_details='1',
    )

    markup = _markup(_activity_row(item))

    assert 'Запуск сервиса' in markup
    assert 'Координировал запуск с командой' in markup
    assert 'Координировал запуск платёжного сервиса' in markup
    assert 'Из памяти' in markup
    assert 'var(--sis-surface-muted-bg)' in markup
    assert 'data-preview-truncated' in markup
    assert 'chat.activity.preview.truncated' in markup
    assert 'monospace' not in markup
    assert '<pre' not in markup
    assert '"data-step-row":"true"' in markup


@pytest.mark.parametrize('kind', ['page', 'text'])
def test_text_preview_kinds_render_normal_typography_and_items(kind: str) -> None:
    """Страница и текст используют обычный шрифт."""
    item = _row(
        preview_kind=kind,
        preview_title='Сводка страницы',
        preview_subtitle='example.com',
        preview_quote='Фрагмент результата',
        preview_source='Фрагмент результата',
        preview_items=[{'label': 'Фрагмент', 'text': 'Python и SQL'}],
    )

    markup = _markup(_activity_row(item))

    assert 'Сводка страницы' in markup
    assert 'example.com' in markup
    assert 'Фрагмент' in markup
    assert 'Python и SQL' in markup
    assert 'Фрагмент результата' in markup
    assert 'monospace' not in markup
    assert '<pre' not in markup
    assert 'fontFamily' not in markup


def test_memory_items_without_quote_still_name_the_source() -> None:
    """Список найденных записей без цитаты всё равно подписывает источник."""
    item = _row(
        preview_kind='memory',
        preview_quote='',
        preview_source='Из памяти',
        preview_items=[
            {'label': 'Запуск сервиса', 'text': 'Координировал запуск'},
            {'label': 'Витрина данных', 'text': 'Добавил повторные платежи'},
        ],
    )

    markup = _markup(_activity_row(item))

    assert markup.count('Из памяти') == 1
    assert 'Запуск сервиса' in markup
    assert 'Координировал запуск' in markup
    assert 'Витрина данных' in markup
    assert 'Добавил повторные платежи' in markup


def test_text_preview_source_is_rendered_once_with_quote() -> None:
    """При наличии цитаты источник не дублируется подписью списка."""
    item = _row(
        preview_kind='memory',
        preview_quote='Координировал запуск платёжного сервиса',
        preview_source='Из памяти',
        preview_items=[{'label': 'Запуск сервиса', 'text': 'Координировал запуск'}],
    )

    markup = _markup(_activity_row(item))

    assert markup.count('Из памяти') == 1
    assert 'Координировал запуск платёжного сервиса' in markup
    assert 'Запуск сервиса' in markup


def test_document_preview_has_decorative_cover_title_subtitle_and_version() -> None:
    """Документ: условная обложка 48×64 / 36×48 с aria-hidden, без картинок и ссылок."""
    item = _row(
        kind='document',
        preview_kind='document',
        preview_title='AI Engineer',
        preview_subtitle='markdown',
        preview_version='3',
        preview_truncated='0',
    )

    markup = _markup(_activity_row(item))

    assert '"data-document-cover":"true"' in markup
    assert '"aria-hidden":"true"' in markup
    assert '["width"] : "36px"' in markup
    assert '["height"] : "48px"' in markup
    assert '["width"] : "48px"' in markup
    assert '["height"] : "64px"' in markup
    assert 'AI Engineer' in markup
    assert 'markdown' in markup
    assert 'chat.activity.preview.document_version' in markup
    assert '<img' not in markup
    assert 'src:' not in markup
    assert 'http' not in markup


def test_document_preview_falls_back_to_catalog_title() -> None:
    """Без безопасного названия документ называет каталог, а не пустую строку."""
    markup = _markup(_activity_row(_row(preview_kind='document', preview_title='')))

    assert 'chat.activity.preview.document_title' in markup
    assert '"data-document-cover":"true"' in markup


def test_preview_never_renders_raw_args_or_result_json() -> None:
    """Даже при сырых превью в строке чат показывает только человеческий результат."""
    item = _row(
        preview_kind='text',
        preview_quote='Короткий итог',
        args_preview='{"snapshot_id":"s1","query":"секрет"}',
        result_preview='{"status":"ok","data":{"variant_id":"v1"}}',
    )

    markup = _markup(_activity_row(item))

    assert 'Короткий итог' in markup
    for raw in ('snapshot_id', 'variant_id', 'секрет', '{"status"', '<pre'):
        assert raw not in markup, raw


def test_single_expansion_shows_result_without_row_title() -> None:
    """Одиночный шаг раскрывается сразу до результата; заголовок уже в сводке."""
    item = _row(
        preview_kind='memory',
        preview_title='Запуск платёжного сервиса',
        preview_quote='Координировал запуск с командой интеграций',
    )

    markup = _markup(_activity_single_item(item))

    assert '"data-step":"true"' in markup
    assert 'Запуск платёжного сервиса' in markup
    assert 'Координировал запуск с командой интеграций' in markup
    assert 'Поиск в памяти' not in markup
    assert 'data-step-row' not in markup


def test_single_subagent_expansion_shows_answer_markdown_without_internal_name() -> None:
    """Одиночный субагент раскрывает markdown ответа, не показывая имя агента."""
    item = _row(
        is_subagent='1',
        kind='subagent',
        label='Проверка специалиста',
        subagent='code_worker',
        subagent_kind='researcher',
        content='## Замечания\n\nУточнить вклад',
        reasoning='шаг 1',
        has_details='1',
    )

    markup = _markup(_activity_single_item(item))

    assert 'ReactMarkdown' in markup
    assert 'chat.activity.subagent_answer' in markup
    assert 'chat.activity.reasoning' in markup
    assert 'code_worker' not in markup
    assert 'Проверка специалиста' not in markup
    assert 'open:true' not in markup


def test_activity_details_switches_single_and_multi_row_expansion() -> None:
    """Один шаг раскрывается до результата, несколько — отдельными строками."""
    row = _row(preview_kind='memory', preview_quote='Полезный результат')
    single = _activity_details(
        [row],
        '',
        item=_group(run_id='run-steps', single='1', has_details='1'),
        state=ChatState,
    )
    multi = _activity_details(
        [row],
        '',
        item=_group(run_id='run-steps', single='0', has_details='1'),
        state=ChatState,
    )

    single_markup = _markup(single)
    multi_markup = _markup(multi)
    assert 'Полезный результат' in single_markup
    assert 'data-step-row' not in single_markup
    assert '"data-step-row":"true"' in multi_markup
    assert 'Полезный результат' in multi_markup


def test_activity_details_shows_sample_labels_and_retry_above_selection() -> None:
    """Неполная выборка подписывает критерий и даёт повтор чтения при ошибке."""
    item = _group(
        run_id='run-steps',
        hidden_label='Показать все шаги (12)',
        sample_label='Последние 3 из 12',
        problems_note='Ещё проблем: 2',
    )
    details = _activity_details(
        [_row()],
        'Показать все шаги (12)',
        item=item,
        state=ChatState,
    )
    markup = _markup(details)
    pairs = _cond_pairs(details.render())

    assert 'Последние 3 из 12' in markup
    assert 'Ещё проблем: 2' in markup
    assert 'data-activity-sample' in markup
    assert 'chat.activity.retry_load' in markup
    assert '"data-action":"show-full-activity"' in markup
    assert 'borderLeft' in markup or 'border-left' in markup
    # Подпись выборки скрывается после загрузки полного следа.
    assert any(
        'activity_full_loaded' in condition and 'data-activity-sample' in true_value
        for condition, true_value, _ in pairs
    )
    # Кнопка повтора появляется только при notice и незагруженном следе.
    retry_line = next(line for line in markup.splitlines() if 'chat.activity.retry_load' in line)
    assert 'activity_full_notice' in retry_line
    assert 'activity_full_loaded' in retry_line
    assert 'Показать все шаги (12)' in retry_line


def test_activity_details_has_one_guide_and_no_nested_cards() -> None:
    """Детали идут по одной направляющей; строки без собственных карточек."""
    source = inspect.getsource(_activity_details)
    row_source = inspect.getsource(_activity_row)

    assert 'border_left' in source
    assert 'margin_left=SPACE.gap_md' in source
    assert 'padding_left=SPACE.gap_sm' in source
    assert 'rx.card(' not in source
    assert 'rx.card(' not in row_source
    assert 'background=' not in row_source


def test_subagent_row_has_one_line_and_separate_collapsed_reasoning() -> None:
    """Субагент: роль, ответ markdown и отдельный свёрнутый reasoning."""
    item = _row(
        is_subagent='1',
        kind='subagent',
        label='Проверка специалиста',
        subagent='general_purpose',
        subagent_kind='researcher',
        content='## Итог\n\n**важно**',
        reasoning='шаг 1',
        card_status='complete',
        duration='1.2 с',
        status_label='готово',
        has_details='1',
    )

    markup = _markup(subagent_card(item))

    assert 'LucideUserRound' in markup
    assert 'Проверка специалиста' in markup
    assert 'general_purpose' not in markup
    assert '1.2 с' not in markup
    assert 'готово' not in markup
    assert 'ReactMarkdown' in markup
    assert 'chat.activity.reasoning' in markup
    assert 'open:true' not in markup
    assert '"data-step-row":"true"' in markup


def test_queue_notice_renders_only_with_queue_and_draft() -> None:
    """Подсказка очереди живёт между полем и действиями и не трогает footer."""
    source = inspect.getsource(composer_card)
    notice_source = inspect.getsource(_queue_notice)

    assert 'state.can_queue & state.has_draft & ~state.context_send_blocked' in notice_source
    assert 'chat.composer.queue_notice' in notice_source
    assert 'data-composer-queue-notice' in notice_source
    assert 'TOKENS.text_muted' in notice_source
    assert source.index('_composer_field(state=state)') < source.index('_queue_notice(state=state)')
    assert source.index('_queue_notice(state=state)') < source.index('_composer_footer(state=state')

    component = _queue_notice(state=ChatState)
    markup = _markup(component)
    pairs = _cond_pairs(component.render())
    assert 'data-composer-queue-notice' in markup
    assert 'chat.composer.queue_notice' in markup
    assert 'var(--sis-text-muted)' in markup
    assert 'whiteSpace' in markup
    assert any(
        'can_queue' in condition
        and 'has_draft' in condition
        and 'context_send_blocked' in condition
        and 'data-composer-queue-notice' in true_value
        and 'data-composer-queue-notice' not in false_value
        for condition, true_value, false_value in pairs
    )


def test_activity_preview_returns_empty_for_none_kind() -> None:
    """`preview_kind='none'` не рисует пустую рамку и не выдумывает результат."""
    markup = _markup(_activity_preview(_row(preview_kind='none', show_affects='0')))

    assert 'data-activity-based-on' not in markup
    assert 'surface-muted-bg' not in markup
    assert 'data-document-cover' not in markup
