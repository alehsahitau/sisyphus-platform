"""Раздел «Исследования»: разметка формы, карточки, foreach-key и диалог результата."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import reflex as rx

from src.ui_reflex.i18n import CATALOGS
from src.ui_reflex.workspace.components.research import _card, _result_dialog, research_content
from src.ui_reflex.workspace.sections.research import (
    RESEARCH_QUESTION_MAX_CHARS,
    RESEARCH_TITLE_MAX_CHARS,
)

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')


def _markup(component: rx.Component) -> str:
    """Плоское дерево компонента: подписи, `Var`-выражения и props."""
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


def _item(task_id: str = 'research_1', *, status: str = 'queued') -> dict[str, str]:
    """Строка карточки в том виде, в каком её отдаёт секция."""
    return {
        'research_task_id': task_id,
        'title': 'Рынок облачных сервисов',
        'question': 'Какие навыки требуют в проектах?',
        'question_excerpt': 'Какие навыки требуют в проектах?',
        'status': status,
        'status_label': 'в очереди',
        'status_tone': 'neutral',
        'error_label': '',
        'created_at': '16.12 12:00',
        'created_at_iso': '2026-12-16T12:00:00+00:00',
        'updated_at': '16.12 12:05',
        'updated_at_iso': '2026-12-16T12:05:00+00:00',
        'can_cancel': 'true' if status in {'queued', 'running'} else 'false',
        'can_open_result': 'true' if status in {'completed', 'degraded'} else 'false',
        'cancel_aria': 'Отменить исследование: Рынок облачных сервисов',
        'open_result_aria': 'Открыть результат: Рынок облачных сервисов',
    }


def test_research_content_has_labeled_form_and_events() -> None:
    """Форма связана с полями, лимитами и событиями запуска/обновления."""
    # Act
    markup = _markup(research_content())

    # Assert: поля с постоянными подписями и лимитами backend/UI.
    assert 'htmlFor:"research-title"' in markup
    assert 'id:"research-title"' in markup
    assert 'htmlFor:"research-question"' in markup
    assert 'id:"research-question"' in markup
    assert f'maxLength:{RESEARCH_TITLE_MAX_CHARS}' in markup or f'max_length:{RESEARCH_TITLE_MAX_CHARS}' in markup
    assert f'maxLength:{RESEARCH_QUESTION_MAX_CHARS}' in markup or (
        f'max_length:{RESEARCH_QUESTION_MAX_CHARS}' in markup
    )
    for event in ('set_title', 'set_question', 'start_research', 'refresh_research'):
        assert event in markup, event
    # Опрос идёт скрытым видимым триггером, а не `rx.moment` на скрытой вкладке.
    assert 'poll_research' in markup
    assert '"data-visible-poll":"research"' in markup
    assert '"data-poll-interval":"10000"' in markup
    source = Path(research_content.__code__.co_filename).read_text(encoding='utf-8')
    assert 'rx.moment(' not in source


def test_research_card_is_keyed_by_stable_id() -> None:
    """Карточка списка несёт ключ по `research_task_id`, а не по индексу."""
    # Act
    card = _card(_item('research_stable'))

    # Assert
    assert card.key == 'research_stable'
    markup = _markup(card)
    assert 'data-research-task' in markup
    assert 'research_stable' in markup
    assert 'в очереди' in markup
    assert '2026-12-16T12:00:00+00:00' in markup
    assert '2026-12-16T12:05:00+00:00' in markup


def _cond_names(component: Any) -> list[str]:
    """Условия `rx.cond` карточки: ветки обоих исходов не путаются с видимым DOM."""
    rendered: dict[str, Any] = component.render()

    def walk(node: Any) -> list[str]:
        if isinstance(node, (list, tuple)):
            found: list[str] = []
            for nested in node:
                found.extend(walk(nested))
            return found
        if not isinstance(node, dict):
            return []
        found = [str(node.get('cond_state', ''))] if node.get('cond_state') is not None else []
        for nested in node.values():
            found.extend(walk(nested))
        return found

    return walk(rendered)


def test_research_card_actions_depend_on_status() -> None:
    """Действия карточки управляются флагами статуса из секции."""
    # Arrange: Var — та же форма элемента, что приходит из `rx.foreach`.
    active = _card(rx.Var.create(_item(status='running')))
    done = _card(rx.Var.create(_item(status='completed')))
    active_conditions = '\n'.join(_cond_names(active))
    done_conditions = '\n'.join(_cond_names(done))

    # Assert: ветки действий выбираются флагами `can_*`, а не статусом в UI.
    assert 'can_cancel' in active_conditions
    assert 'can_open_result' in active_conditions
    assert 'can_open_result' in done_conditions
    active_markup = _markup(active)
    done_markup = _markup(done)
    assert 'data-research-cancel' in active_markup
    assert 'cancel_research' in active_markup
    assert 'data-research-open' in active_markup
    assert 'data-research-open' in done_markup
    assert 'open_result' in done_markup
    assert 'data-research-cancel' in done_markup
    assert 'Отменить исследование: Рынок облачных сервисов' in active_markup
    assert 'Открыть результат: Рынок облачных сервисов' in done_markup


def test_research_card_exposes_full_question_in_title_attribute() -> None:
    """Обрезанный фрагмент вопроса хранит полный текст в нативном `title`."""
    # Arrange
    long_question = 'Какой полный вопрос исследования ' * 20
    item = _item('research_long')
    item['question'] = long_question
    item['question_excerpt'] = long_question[:239] + '…'

    # Act
    markup = _markup(_card(item))

    # Assert
    assert 'data-research-question' in markup
    assert f'title:"{long_question}"' in markup
    assert item['question_excerpt'] in markup


def test_research_card_shows_degraded_reason() -> None:
    """Деградация не улучшается до готовности и объясняет причину."""
    # Arrange
    item = _item(status='degraded')
    item['error_label'] = 'Задача завершилась частично: результат может быть неполным.'
    item['status_label'] = 'с ограничениями'
    item['status_tone'] = 'warning'

    # Act
    markup = _markup(_card(item))

    # Assert
    assert 'Задача завершилась частично: результат может быть неполным.' in markup
    assert 'с ограничениями' in markup
    assert 'data-research-open' in markup


def test_research_list_uses_explicit_flags_not_cond_on_list() -> None:
    """Условия списка опираются на boolean-флаги, а не на список в `rx.cond`."""
    # Act
    markup = _markup(research_content())

    # Assert
    assert 'has_research_tasks' in markup
    assert 'research_load_failed' in markup
    assert '.research_tasks_rx_state_' in markup
    assert 'data-research-retry' in markup


def test_result_dialog_is_accessible_and_read_only() -> None:
    """Диалог результата — Radix Dialog с закрытием и прокручиваемым текстом."""
    # Act
    component = _result_dialog()
    names = _markup(component)
    tree = json.dumps(component.render(), ensure_ascii=False)

    # Assert
    assert 'RadixThemesDialog.Root' in names
    assert 'RadixThemesDialog.Content' in names
    assert 'RadixThemesDialog.Title' in names
    assert 'RadixThemesDialog.Description' in names
    assert 'RadixThemesDialog.Close' in names
    assert 'close_result' in names
    assert 'result_open' in names
    assert 'data-research-result' in names
    assert 'overflowY' in names or 'overflow_y' in names
    assert 'maxHeight' in names or 'max_height' in names
    # Портал получает явные токены темы, а не зависит от каскада Radix.
    assert '--sis-surface-raised' in names
    assert '--sis-text-primary' in names
    # Полный вопрос и длинные строки переносятся, а не обрезаются.
    assert 'result_question' in names
    assert 'research.question_label' in names
    assert 'data-research-result-question' in names
    assert 'overflowWrap' in names
    assert 'wordBreak' in names
    # Текст результата read-only: полей ввода и ссылки на скрытый чат нет.
    assert 'textarea' not in tree.lower()
    assert 'data-chat' not in tree
    assert '/chat' not in tree


def test_research_content_has_no_chat_conversation_links() -> None:
    """Карточка и раздел не ссылаются на скрытый разговор задачи."""
    # Act
    markup = _markup(research_content())

    # Assert
    assert '/chat' not in markup
    assert 'conversation_id' not in markup
    assert 'run_id' not in markup


def test_research_i18n_keys_exist_in_both_locales() -> None:
    """Ключи раздела присутствуют в RU и EN каталогах."""
    # Act
    required = {
        'nav.research',
        'research.page_title',
        'research.form_title',
        'research.create',
        'research.empty',
        'research.error_load',
        'research.cancel',
        'research.open_result',
        'research.question_label',
        'research.result_missing',
        'research.status.queued',
        'research.status.running',
        'research.status.completed',
        'research.status.failed',
        'research.status.cancelled',
        'research.status.degraded',
        'research.reason.run_lost',
    }
    missing = {key for key in required for locale in ('ru', 'en') if key not in CATALOGS[locale]}

    # Assert
    assert missing == set()
    assert CATALOGS['ru']['nav.research'] == 'Исследования'
    assert CATALOGS['en']['nav.research'] == 'Research'
