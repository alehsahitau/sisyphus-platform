"""Ответвление разговора: черновик ветки, карточка источника и старт первого хода.

Ветка создаётся лениво: до первого send серверная запись не нужна, UI держит
только исходные метаданные и показывает приветствие с карточкой «Ответвление
от …». Клиент не придумывает `conversation_id`/`thread_id` — их возвращает
`StartForkedTurnCommand`-сценарий. Модуль не импортирует состояния чата, чтобы
не создать цикл; функции меняют переданное состояние-представление.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import uuid4

import reflex as rx

from src.application.errors import ApplicationError
from src.infrastructure.logging import get_logger
from src.ui_reflex.chat import drafts as chat_drafts
from src.ui_reflex.chat.follow import BUSY_STATUSES
from src.ui_reflex.chat.watcher import CONNECTED
from src.ui_reflex.design.layout import BORDERS, ICONS, RADII, SPACE, TYPE
from src.ui_reflex.design.tokens import TOKENS
from src.ui_reflex.i18n import format_short_datetime, resolve, t, translate_error
from src.ui_reflex.workspace.navigation import router_path, section_route

__all__ = [
    'MAX_FORK_EXCERPT_CHARS',
    'apply_page_branch',
    'branch_card',
    'branch_fields',
    'build_forked_turn_command',
    'carry_fork_draft',
    'clear_branch_card',
    'clear_fork_draft',
    'send_fork_prompt',
    'start_fork',
]

_log = get_logger(__name__)

#: Совпадает с серверной границей выдержки ответа для карточки ветки.
MAX_FORK_EXCERPT_CHARS = 280


def _field(item: Any, name: str, default: Any = None) -> Any:
    """Прочитать поле из DTO или словаря (совместимость с фейками тестов)."""
    if isinstance(item, Mapping):
        return item.get(name, default)
    return getattr(item, name, default)


def _locale(state: Any) -> str:
    """Локаль состояния или локаль по умолчанию."""
    return str(getattr(state, 'locale', '') or 'ru')


def branch_fields(fork: Any, *, locale: str = 'ru') -> dict[str, Any]:
    """Собрать JSON-примитивы карточки ветки из `page.fork`."""
    if fork is None:
        return {
            'branch_title': '',
            'branch_excerpt': '',
            'branch_count': 0,
            'branch_created_at': '',
            'branch_created_at_iso': '',
        }
    title = str(_field(fork, 'source_title', '') or '')
    excerpt = str(_field(fork, 'source_excerpt', '') or '').strip()
    try:
        count = int(_field(fork, 'message_count', 0) or 0)
    except (TypeError, ValueError) as exc:
        # Счётчик — витринное поле: битое значение не ломает карточку, а само
        # значение может содержать пользовательские данные — логируем только тип.
        _log.debug(
            'ветка: число сообщений не прочитано',
            extra={'field': 'message_count', 'error_type': type(exc).__name__},
        )
        count = 0
    created = _field(fork, 'created_at', None)
    iso = ''
    label = ''
    if created is not None:
        iso = created.isoformat() if hasattr(created, 'isoformat') else str(created)
        label = format_short_datetime(created, locale) if isinstance(created, datetime) else iso
    return {
        'branch_title': title,
        'branch_excerpt': excerpt,
        'branch_count': max(count, 0),
        'branch_created_at': label,
        'branch_created_at_iso': iso,
    }


def apply_page_branch(state: Any, page: Any) -> None:
    """Заполнить карточку открытой ветки из `page.fork` (и очистить старую)."""
    fields = branch_fields(getattr(page, 'fork', None), locale=_locale(state))
    for name, value in fields.items():
        setattr(state, name, value)


def clear_branch_card(state: Any) -> None:
    """Очистить карточку открытой ветки при сбросе диалога."""
    state.branch_title = ''
    state.branch_excerpt = ''
    state.branch_count = 0
    state.branch_created_at = ''
    state.branch_created_at_iso = ''


def clear_fork_draft(state: Any) -> None:
    """Очистить черновик ответвления, не трогая карточку открытой ветки."""
    state.source_conversation_id = ''
    state.source_run_id = ''
    state.source_title = ''
    state.source_excerpt = ''
    state.source_count = 0
    state.has_fork_draft = False


def carry_fork_draft(state: Any) -> None:
    """Перенести метаданные черновика в карточку ветки и очистить черновик.

    Сразу после приёма хода `page.fork` ещё не перечитывался, поэтому карточка
    должна остаться видимой до reload; сервер подтвердит её тем же источником.
    """
    state.branch_title = state.source_title
    state.branch_excerpt = state.source_excerpt
    state.branch_count = state.source_count
    state.branch_created_at = ''
    state.branch_created_at_iso = ''
    clear_fork_draft(state)


def _notify(state: Any, text: str, kind: str) -> None:
    """Показать notice через метод состояния; вне полного состояния — no-op."""
    notify = getattr(state, '_notify', None)
    if callable(notify):
        notify(text, kind)


def _find_answer(state: Any, run_id: str) -> tuple[str, int] | None:
    """Найти финальный ответ ассистента по `run_id` и число сообщений до него."""
    for attr, timeline in (('_messages', False), ('timeline', True)):
        rows = getattr(state, attr, None) or []
        for index, item in enumerate(rows):
            if not isinstance(item, Mapping):
                continue
            if item.get('role') != 'assistant' or str(item.get('run_id') or '') != run_id:
                continue
            text = str(item.get('text') or '')
            if not text.strip():
                continue
            count = sum(
                1 for row in rows[: index + 1] if isinstance(row, Mapping) and row.get('role') in {'user', 'assistant'}
            )
            if timeline:
                # В timeline между сообщениями стоят шаги и квитанции: считаем
                # только реплики, иначе счётчик ветки раздувается.
                count = sum(
                    1
                    for row in rows[: index + 1]
                    if isinstance(row, Mapping)
                    and row.get('kind', 'message') == 'message'
                    and row.get('role') in {'user', 'assistant'}
                )
            return text, max(count, 1)
    return None


def _source_title(state: Any, conversation_id: str) -> str:
    """Заголовок исходного разговора из списка чатов либо первой реплики."""
    for item in getattr(state, 'conversations', None) or []:
        if isinstance(item, Mapping) and str(item.get('conversation_id') or '') == conversation_id:
            return str(item.get('title') or '')
    candidate = getattr(state, 'conversation_title', '')
    if isinstance(candidate, str) and candidate:
        return candidate
    for item in getattr(state, '_messages', None) or []:
        if isinstance(item, Mapping) and item.get('role') == 'user':
            text = ' '.join(str(item.get('text') or '').split())
            if text:
                return text[:120]
    return ''


def _excerpt(text: str) -> str:
    """Сжать пробелы ответа и ограничить выдержку той же границей, что сервер."""
    collapsed = ' '.join(text.split())
    return collapsed[:MAX_FORK_EXCERPT_CHARS]


async def start_fork(state: Any, run_id: str) -> Any:  # noqa: PLR0911 - линейные отказы валидации
    """Создать черновик ответвления от финального ответа и открыть `/chat`.

    Серверная запись не создаётся: до первого send пользователь видит новый
    черновик с карточкой источника, а выбранные модель/reasoning/агент
    сохраняются для первого хода ветки.
    """
    target_run = str(run_id or '').strip()
    locale = _locale(state)
    user_id = await state._principal()
    if user_id is None:
        _notify(state, resolve('chat.notice.auth_required', locale), 'error')
        return None
    if not target_run:
        _notify(state, resolve('chat.notice.conversation_unavailable', locale), 'error')
        return None
    if str(getattr(state, 'status', '') or '') in BUSY_STATUSES:
        # Во время активного запуска кнопка скрыта, но guard обязателен и для
        # прямого вызова события из протокола.
        return None
    source_conversation_id = str(
        getattr(state, '_conversation_id', '') or getattr(state, 'active_conversation', '') or ''
    ).strip()
    if not source_conversation_id:
        _notify(state, resolve('chat.notice.conversation_unavailable', locale), 'error')
        return None
    found = _find_answer(state, target_run)
    if found is None:
        _notify(state, resolve('chat.notice.conversation_unavailable', locale), 'error')
        return None
    answer_text, source_count = found
    excerpt = _excerpt(answer_text)
    if not excerpt:
        _notify(state, resolve('chat.notice.conversation_unavailable', locale), 'error')
        return None
    source_title = _source_title(state, source_conversation_id)
    selected_model = str(getattr(state, 'selected_model', '') or '')
    selected_reasoning = str(getattr(state, 'selected_reasoning', '') or 'auto')
    selected_agent_id = str(getattr(state, 'selected_agent_id', '') or '')
    model_manual = bool(getattr(state, 'model_manual', False))
    state._reset_view()
    if hasattr(state, 'active_conversation'):
        state.active_conversation = ''
    if hasattr(state, '_principal_user_id'):
        state._principal_user_id = user_id
    state.selected_model = selected_model
    # Явный переход в ветку фиксирует текущую модель: on_load нового маршрута
    # не должен переключить её на другую «основную» модель провайдера.
    state.model_manual = True if selected_model else model_manual
    state.selected_reasoning = selected_reasoning
    state.selected_agent_id = selected_agent_id
    chat_drafts.clear_current(state)
    state.source_conversation_id = source_conversation_id
    state.source_run_id = target_run
    state.source_title = source_title
    state.source_excerpt = excerpt
    state.source_count = source_count
    state.has_fork_draft = True
    _log.info(
        'reflex: создан черновик ответвления',
        extra={
            'user_id': user_id,
            'conversation_id': source_conversation_id,
            'run_id': target_run,
        },
    )
    chat_route = section_route('chat')
    router = getattr(state, 'router', None)
    if router is not None and router_path(router) == chat_route:
        return None
    return rx.redirect(chat_route, replace=True)


def build_forked_turn_command(**fields: Any) -> Any:
    """Собрать `StartForkedTurnCommand` из application-слоя (ленивый импорт)."""
    from src.application.shared import dto as shared_dto  # noqa: PLC0415 - DTO приходит из backend-интеграции

    command_cls = getattr(shared_dto, 'StartForkedTurnCommand', None)
    if command_cls is None:
        raise RuntimeError('StartForkedTurnCommand недоступен в application DTO')
    return command_cls(**fields)


def _select(condition: Any, true_value: Any, false_value: Any) -> Any:
    """Выбрать значение на сервере для Python-bool или отдать `rx.cond` для `Var`."""
    if isinstance(condition, bool):
        return true_value if condition else false_value
    return rx.cond(condition, true_value, false_value)


def _branch_title_row(source_title: Any) -> rx.Component:
    """Заголовок карточки: «Ответвление от <тема>» либо нейтральная подпись."""
    prefix = rx.text(
        t('chat.fork.origin'),
        font_size=TYPE.meta,
        color=TOKENS.text_muted,
        white_space='nowrap',
    )
    title_text = rx.text(
        source_title,
        font_size=TYPE.body_sm,
        weight='medium',
        color=TOKENS.text_primary,
        min_width='0',
        overflow_wrap='anywhere',
    )
    if isinstance(source_title, str):
        if source_title.strip():
            return rx.hstack(
                rx.icon('split', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
                prefix,
                title_text,
                spacing='2',
                align='center',
                wrap='wrap',
                min_width='0',
                width='100%',
            )
        return rx.hstack(
            rx.icon('split', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
            rx.text(
                t('chat.history_untitled'),
                font_size=TYPE.body_sm,
                weight='medium',
                color=TOKENS.text_primary,
            ),
            spacing='2',
            align='center',
            min_width='0',
            width='100%',
        )
    return rx.hstack(
        rx.icon('split', size=ICONS.sm, color=TOKENS.text_muted, flex_shrink='0'),
        rx.cond(
            source_title != '',
            rx.hstack(prefix, title_text, spacing='2', align='center', wrap='wrap', min_width='0'),
            rx.hstack(
                prefix,
                rx.text(
                    t('chat.history_untitled'),
                    font_size=TYPE.body_sm,
                    weight='medium',
                    color=TOKENS.text_primary,
                ),
                spacing='2',
                align='center',
            ),
        ),
        spacing='2',
        align='center',
        wrap='wrap',
        min_width='0',
        width='100%',
    )


def branch_card(*, state: Any = None) -> rx.Component:
    """Карточка ответвления: источник, выдержка ответа и число сообщений.

    Показывается в пустом черновике ветки, пустой открытой ветке и над лентой
    открытого разговорного ответвления. Идентификаторы источника наружу не
    выводятся: только тема, выдержка и счётчик.
    """
    if state is None:
        from src.ui_reflex.chat.state import ChatState  # noqa: PLC0415 - разрыв цикла с состоянием

        state = ChatState
    draft = getattr(state, 'has_fork_draft', False)
    source_title = _select(
        draft,
        getattr(state, 'source_title', ''),
        getattr(state, 'branch_title', ''),
    )
    excerpt = _select(
        draft,
        getattr(state, 'source_excerpt', ''),
        getattr(state, 'branch_excerpt', ''),
    )
    count = _select(
        draft,
        getattr(state, 'source_count', 0),
        getattr(state, 'branch_count', 0),
    )
    created = _select(draft, '', getattr(state, 'branch_created_at', ''))
    count_label = getattr(state, 'branch_count_label', '')
    if isinstance(count_label, str) and count_label == '':
        count_label = count

    excerpt_row: rx.Component
    if isinstance(excerpt, str):
        excerpt_row = (
            rx.text(
                excerpt,
                font_size=TYPE.meta,
                color=TOKENS.text_secondary,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            )
            if excerpt
            else rx.fragment()
        )
    else:
        excerpt_row = rx.cond(
            excerpt != '',
            rx.text(
                excerpt,
                font_size=TYPE.meta,
                color=TOKENS.text_secondary,
                white_space='normal',
                overflow_wrap='anywhere',
                width='100%',
            ),
            rx.fragment(),
        )

    count_row: rx.Component
    if isinstance(count, int):
        count_row = (
            rx.text(
                count_label,
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='nowrap',
            )
            if count > 0
            else rx.fragment()
        )
    else:
        count_row = rx.cond(
            count > 0,
            rx.text(
                count_label,
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='nowrap',
            ),
            rx.fragment(),
        )

    created_row: rx.Component
    if isinstance(created, str):
        created_row = (
            rx.text(
                created,
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='nowrap',
            )
            if created
            else rx.fragment()
        )
    else:
        # Для черновика `created` уже выбран как пустая строка, поэтому
        # достаточно одного условия без `~draft`.
        created_row = rx.cond(
            created != '',
            rx.text(
                created,
                font_size=TYPE.micro,
                color=TOKENS.text_muted,
                white_space='nowrap',
            ),
            rx.fragment(),
        )

    meta_row: rx.Component = rx.hstack(
        count_row,
        created_row,
        spacing='2',
        align='center',
        wrap='wrap',
        width='100%',
    )

    visible_children = [
        _branch_title_row(source_title),
        excerpt_row,
        meta_row,
    ]
    attrs = {
        'data-branch-origin': 'true',
        'data-branch-card': 'true',
        'data-branch-draft': rx.cond(draft, 'true', 'false') if not isinstance(draft, bool) else str(draft).lower(),
        'data-branch-count': count,
    }
    component: rx.Component = rx.box(
        rx.vstack(
            *visible_children,
            spacing='1',
            align_items='start',
            width='100%',
            min_width='0',
        ),
        role='note',
        aria_label=t('chat.fork.origin'),
        custom_attrs=attrs,
        width='100%',
        max_width='100%',
        min_width='0',
        box_sizing='border-box',
        padding=SPACE.gap_md,
        background=TOKENS.surface_muted_bg,
        border=f'{BORDERS.hairline} solid {TOKENS.border_default}',
        border_radius=RADII.card,
    )
    return component


async def send_fork_prompt(state: Any, container: Any, prompt: str, *, user_id: str) -> Any:
    """Отправить первый ход ветки: сервер сам создаёт разговор и thread.

    Черновик ветки остаётся при отказе и переносится в карточку открытой
    ветки после успешного приёма. Клиент не передаёт `conversation_id` и
    `thread_id`: их возвращает `StartForkedTurnUseCase`.
    """
    source_conversation_id = state.source_conversation_id
    source_run_id = state.source_run_id
    if not source_conversation_id or not source_run_id:
        state._notify(resolve('chat.notice.conversation_unavailable', state.locale), 'error')
        return
    if not state._pending_turn_key:
        # Тот же контракт повтора, что у обычного хода: ключ живёт только
        # до конца попытки и не переживает её отказ.
        state._pending_turn_key = f'fork-{source_conversation_id}:{uuid4().hex}'
    try:
        command = build_forked_turn_command(
            user_id=user_id,
            user_role=await state._principal_role(),
            source_conversation_id=source_conversation_id,
            source_run_id=source_run_id,
            prompt=prompt,
            command=None,
            modes=state._turn_modes() or None,
            session_agent_id=state.selected_agent_id or None,
            chat_profile=None,
            idempotency_key=state._pending_turn_key,
            execution_class='interactive',
        )
        record = await container.start_forked_turn_use_case.execute(command)
    except ApplicationError as exc:
        _log.error(
            'reflex: ответвление отклонено прикладной ошибкой',
            extra={
                'user_id': user_id,
                'conversation_id': source_conversation_id,
                'run_id': source_run_id,
                'code': exc.code,
                'error_type': type(exc).__name__,
            },
        )
        if exc.code == 'busy':
            state._notify(resolve('chat.notice.conversation_busy', state.locale), 'info')
            return
        state._notify(translate_error(exc.code, state.locale, message=exc.message), 'error')
        return
    except Exception as exc:  # noqa: BLE001 - широкий перехват на границе адаптера
        _log.error(
            'reflex: ответвление не начато',
            extra={
                'user_id': user_id,
                'conversation_id': source_conversation_id,
                'run_id': source_run_id,
                'error_type': type(exc).__name__,
            },
            exc_info=True,
        )
        state._notify(resolve('chat.notice.send_failed', state.locale), 'error')
        return
    finally:
        # Отказ не закрепляет ключ: следующий ход с новым текстом иначе
        # получил бы 409 «другой запрос с тем же ключом».
        state._pending_turn_key = ''
    conversation_id = str(getattr(record, 'conversation_id', '') or '')
    thread_id = str(getattr(record, 'thread_id', '') or '')
    run_id = str(getattr(record, 'run_id', '') or '')
    if not conversation_id or not run_id:
        _log.error(
            'reflex: ответвление не вернуло идентификаторы',
            extra={'user_id': user_id, 'error_type': type(record).__name__},
        )
        state._notify(resolve('chat.notice.send_failed', state.locale), 'error')
        return
    state._conversation_id = conversation_id
    state._thread_id = thread_id or conversation_id
    # Метаданные черновика остаются карточкой ветки до reload, когда их
    # подтвердит `page.fork`; сам черновик после успеха очищается.
    carry_fork_draft(state)
    view = state._view()
    view.start_turn(prompt, run_id=run_id)
    state._sync(view)
    # Новый запуск этого клиента снова подтверждает наблюдение.
    state.connection_status = CONNECTED
    state._detached_notice = False
    chat_drafts.clear_current(state)
    chat_drafts.clear_key(state, chat_drafts.DRAFT_NEW_KEY)
    await state._after_turn_accepted(container, user_id=user_id)
    _log.info(
        'reflex: ответвление принято',
        extra={'run_id': run_id, 'conversation_id': conversation_id},
    )
    yield type(state).follow_run
    redirect = state._post_turn_redirect(conversation_id)
    if redirect is not None:
        # Адрес ветки фиксируется после приёма хода: reload вернёт в неё же.
        yield redirect
