# mypy: disable-error-code="call-arg"
"""Раздел «Токены CLI»: одноразовый показ, список без секретов и подтверждение отзыва.

Сырой токен — единственное исключение из правила «секрет не в публичном
состоянии»: пользователь обязан увидеть его один раз. Тесты закрывают границу
этого исключения — dismiss, уход из раздела и сброс principal.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from src.application.errors import InvalidCommandError, NotFoundError
from src.application.identity.api_tokens import MAX_ACTIVE_TOKENS_PER_USER
from src.ui_reflex.i18n import resolve, translate_error
from src.ui_reflex.workspace.cli_tokens_state import CliTokensState
from src.ui_reflex.workspace.components.settings import (
    _cli_token_once_panel,
    _cli_token_row,
    _cli_tokens_section,
)
from src.ui_reflex.workspace.sections.tokens import create_token, revoke_token
from src.ui_reflex.workspace.state import WorkspaceState

_UNICODE_ESCAPE = re.compile(r'\\u([0-9a-fA-F]{4})')

_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)

#: Сырое значение токена в тесте: проверяется только факт гашения, не формат.
_RAW_TOKEN = 'tok-raw-value'  # noqa: S105 - тестовое значение


def _markup(component: Any) -> str:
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


def _summary(name: str, *, revoked: bool = False) -> Any:
    """Строка списка в форме прикладного `ApiTokenSummary`."""
    return SimpleNamespace(
        token_id=f'tok_{name}',
        name=name,
        token_prefix='abcd1234',  # noqa: S106 - префикс, не credential
        created_at=_NOW,
        last_used_at=None,
        expires_at=None,
        revoked_at=_NOW + timedelta(minutes=1) if revoked else None,
    )


def _container(rows: tuple[Any, ...]) -> Any:
    """Контейнер-заглушка с запросом списка."""

    async def _execute(*, user_id: str) -> tuple[Any, ...]:
        del user_id
        return rows

    return SimpleNamespace(list_api_tokens_query=SimpleNamespace(execute=_execute))


async def test_raw_token_is_cleared_by_dismiss_and_section_leave(monkeypatch: Any) -> None:
    """Сырой токен гасится кнопкой `dismiss` и уходом из раздела настроек."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    state.new_cli_token = _RAW_TOKEN
    tokens = CliTokensState(_reflex_internal_init=True, init_substates=False)
    tokens.new_cli_token = _RAW_TOKEN
    workspace = WorkspaceState(_reflex_internal_init=True, init_substates=False)

    async def _get_state(_self: Any, cls: Any) -> Any:
        if cls is CliTokensState:
            return tokens
        return SimpleNamespace(clear_notice=lambda: None)

    monkeypatch.setattr(WorkspaceState, 'get_state', _get_state)

    # Act
    state.dismiss_new_token()
    await workspace._clear_departed_section_notice('settings')

    # Assert
    assert state.new_cli_token == ''
    assert tokens.new_cli_token == ''


async def test_list_rows_carry_no_token_material() -> None:
    """Строка списка — только метаданные: ни сырого токена, ни хеша."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    container = _container((_summary('ноутбук'), _summary('старый', revoked=True)))

    # Act
    await state.load_section_data(container, user_id='usr-1')

    # Assert
    row = state.cli_tokens[0]
    assert row['name'] == 'ноутбук'
    assert row['prefix'].endswith('…')
    assert set(row) == {'token_id', 'name', 'prefix', 'created_at', 'last_used_at', 'revoked'}
    assert 'tok-raw-value' not in str(state.cli_tokens)
    assert state.cli_tokens[1]['revoked'] == '1'


async def test_create_notice_hides_form_at_limit() -> None:
    """При достижении предела форма скрыта, а список объясняет причину."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    rows = tuple(_summary(f'tok-{index}') for index in range(MAX_ACTIVE_TOKENS_PER_USER))
    container = _container(rows)

    # Act
    await state.load_section_data(container, user_id='usr-1')

    # Assert
    assert state.cli_tokens_limit_reached is True
    assert state.cli_tokens_notice == resolve('settings.cli_tokens_limit', state.locale)
    markup = _markup(_cli_tokens_section())
    assert '.cli_tokens_limit_reached' in markup


def test_revoke_asks_for_confirmation() -> None:
    """Отзыв идёт через диалог: строка содержит подтверждённое действие."""
    # Arrange / Act
    markup = _markup(_cli_tokens_section())

    # Assert
    assert '"data-action":"revoke-cli-token-confirm"' in markup
    assert 'settings.cli_tokens_revoke_title' in markup


def test_section_keeps_no_token_after_reset() -> None:
    """Сброс при утрате principal гасит и список, и одноразовый показ."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    state.new_cli_token = _RAW_TOKEN
    state.cli_tokens = [
        {'token_id': 'tok_1', 'name': 'x', 'prefix': 'abcd1234…', 'created_at': '', 'last_used_at': '', 'revoked': '0'}
    ]
    state.cli_tokens_limit_reached = True

    # Act
    state.reset_content()

    # Assert
    assert state.new_cli_token == ''
    assert state.cli_tokens == []
    assert state.cli_tokens_limit_reached is False


class _FailingQuery:
    """Запрос списка, который не отвечает: экран обязан показать причину."""

    async def execute(self, *, user_id: str) -> Any:
        del user_id
        raise RuntimeError('db down')


async def test_load_failure_shows_notice_and_clears_list() -> None:
    """Сбой чтения не оставляет прошлые строки как актуальное состояние."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    state.cli_tokens = [
        {
            'token_id': 'tok_1',
            'name': 'старый',
            'prefix': 'abcd1234…',
            'created_at': '',
            'last_used_at': '',
            'revoked': '0',
        }
    ]
    container = SimpleNamespace(list_api_tokens_query=_FailingQuery())

    # Act
    await state.load_section_data(container, user_id='usr-1')

    # Assert
    assert state.cli_tokens == []
    assert state.cli_tokens_limit_reached is False
    assert state.cli_tokens_notice == resolve('workspace.settings.notice_token_load_failed', state.locale)


async def _no_reload() -> None:
    """Перечитывание не нужно: тест проверяет сообщение действия."""


class _RejectingCreate:
    """Сценарий создания, который отказывает по серверной причине."""

    async def execute(self, *, user_id: str, name: str) -> Any:
        del user_id, name
        raise InvalidCommandError('Достигнут предел активных токенов. Отзовите неиспользуемый.')


async def test_create_token_reports_server_reason() -> None:
    """Предел активных токенов объясняется серверным текстом, а не общим отказом."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    container: Any = SimpleNamespace(create_api_token_use_case=_RejectingCreate())

    # Act
    await create_token(state, container, user_id='usr-1', form_data={'name': 'ноутбук'}, reload=_no_reload)

    # Assert
    assert state.cli_tokens_notice == 'Достигнут предел активных токенов. Отзовите неиспользуемый.'
    assert state.cli_tokens_notice_kind == 'error'
    assert state.new_cli_token == ''


async def test_create_token_requires_name_without_call() -> None:
    """Пустое имя отклоняется до сценария: пользователь видит, что исправить."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    container: Any = SimpleNamespace(create_api_token_use_case=_RejectingCreate())

    # Act
    await create_token(state, container, user_id='usr-1', form_data={'name': '  '}, reload=_no_reload)

    # Assert
    assert state.cli_tokens_notice == resolve('workspace.settings.notice_token_name_required', state.locale)


class _RejectingRevoke:
    """Сценарий отзыва, который не нашёл строку."""

    async def execute(self, *, user_id: str, token_id: str) -> None:
        del user_id
        raise NotFoundError(f'Токен {token_id} не найден.')


async def test_revoke_failure_shows_catalog_text() -> None:
    """Отказ отзыва показывается безопасным текстом каталога, без деталей исключения."""
    # Arrange
    state = CliTokensState(_reflex_internal_init=True, init_substates=False)
    container: Any = SimpleNamespace(revoke_api_token_use_case=_RejectingRevoke())

    # Act
    await revoke_token(state, container, user_id='usr-1', token_id='tok_x', reload=_no_reload)  # noqa: S106 - идентификатор, не секрет

    # Assert
    assert state.cli_tokens_notice == translate_error('not_found', state.locale)
    assert state.cli_tokens_notice_kind == 'error'
    assert 'tok_x' not in state.cli_tokens_notice


def test_copy_button_is_named_by_copy_action() -> None:
    """Кнопка копирования называется действием: иначе AT читает «Создать токен»."""
    # Act
    markup = _markup(_cli_token_once_panel())

    # Assert
    assert 'settings.cli_tokens_copy' in markup
    assert 'settings.cli_tokens_create' not in markup


def test_limit_message_is_not_duplicated_in_section() -> None:
    """Предел объясняет только notice; отдельной второй строки в секции нет."""
    # Act
    markup = _markup(_cli_tokens_section())

    # Assert: текст предела приходит из состояния, а не из второго `t(...)`.
    assert 'settings.cli_tokens_limit' not in markup
    assert '.cli_tokens_limit_reached' in markup


def test_token_row_is_keyed_by_stable_id() -> None:
    """Строка списка несёт `key` по `token_id`: foreach не будет keyed-by-index."""
    # Arrange
    item = {
        'token_id': 'tok_stable',
        'name': 'ноутбук',
        'prefix': 'abcd1234…',
        'created_at': '',
        'last_used_at': '',
        'revoked': '0',
    }

    # Act
    row = _cli_token_row(item)

    # Assert
    assert row.key == 'tok_stable'
