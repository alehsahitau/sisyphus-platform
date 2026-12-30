"""Тесты i18n-ядра: каталоги, `t()`, даты и тексты по кодам ошибок."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime

import pytest

from src.application.errors import ApplicationError, ForbiddenError
from src.application.events import EventEnvelope, EventKind
from src.application.shared.dto import AuthenticatedSessionDTO
from src.domain.entities.models import (
    DEFAULT_LOCALE as DOMAIN_DEFAULT_LOCALE,
    USER_LOCALES,
)
from src.domain.value_objects import OnboardingStatus
from src.ui_reflex.i18n import (
    CATALOGS,
    DEFAULT_LOCALE,
    KEYS,
    LOCALES,
    I18nState,
    catalog_for,
    error_hint,
    format_date,
    format_datetime,
    format_short_datetime,
    plural,
    resolve,
    t,
    translate_error,
)

_PLACEHOLDER = re.compile(r'\{(\w+)\}')
_MOMENT = datetime(2026, 11, 14, 13, 30, tzinfo=UTC)

#: Снимок каталогов после переезда в TOML: (число ключей, размер, SHA-256) на
#: канонический JSON (`sort_keys`, компактные разделители). Меняется только
#: вместе с осознанной правкой текстов и новыми ключами раздела.
_SNAPSHOT: dict[str, tuple[int, int, str]] = {
    'ru': (1507, 124_620, 'bb73d80f2170b3c5ed69690fa3a614fb7c769d259e8ce37d6388df71fa39667d'),
    'en': (1507, 90_866, '9cbe798ee79c0a0165e57c26f2d9c6b0d6bd9aff3ebf1972447709335159bfee'),
}


def _error_codes() -> set[str]:
    """Все машинные коды иерархии `ApplicationError` (включая вложенные классы)."""
    codes: set[str] = set()
    pending: list[type[ApplicationError]] = [ApplicationError]
    while pending:
        current = pending.pop()
        codes.add(current.code)
        pending.extend(current.__subclasses__())
    return codes


def test_locales_match_domain_set() -> None:
    """Набор и порядок локалей не расходится с доменным `USER_LOCALES`."""
    assert set(LOCALES) == USER_LOCALES
    assert DEFAULT_LOCALE == DOMAIN_DEFAULT_LOCALE
    assert LOCALES[0] == DEFAULT_LOCALE
    assert tuple(CATALOGS) == LOCALES


def test_session_dto_defaults_to_default_locale() -> None:
    """Старые конструкторы без `locale` получают RU — тот же дефолт, что в каталоге."""
    principal = AuthenticatedSessionDTO(
        user_id='usr_1',
        username='alice',
        role='user',
        onboarding_status=OnboardingStatus.REGISTERED,
    )
    assert principal.locale == DEFAULT_LOCALE


def test_catalogs_share_the_same_keys() -> None:
    """Обе локали описывают одинаковый набор ключей."""
    assert set(CATALOGS['ru']) == set(CATALOGS['en']) == KEYS


def test_visible_texts_do_not_return_removed_domain_vocabulary() -> None:
    """Экраны решений и citations не возвращают удалённую продуктовую лексику."""
    forbidden = ('профил', 'косвенн')
    forbidden_en = ('profile', 'indirect')
    for locale, words in (('ru', forbidden), ('en', forbidden_en)):
        for key, raw in CATALOGS[locale].items():
            if not key.startswith(('today.', 'workspace.review.', 'workspace.mcp.', 'chat.citation.')):
                continue
            value = str(raw).lower()
            for word in words:
                assert word not in value, (locale, key, value)


def test_catalog_snapshot_did_not_change() -> None:
    """Тексты и набор ключей не меняются без осознанной правки."""
    for locale, (count, size, digest) in _SNAPSHOT.items():
        payload = json.dumps(
            CATALOGS[locale],
            ensure_ascii=False,
            sort_keys=True,
            separators=(',', ':'),
        ).encode('utf-8')
        assert len(CATALOGS[locale]) == count, f'{locale}: изменилось число ключей'
        assert len(payload) == size, f'{locale}: изменился размер каталога'
        assert hashlib.sha256(payload).hexdigest() == digest, f'{locale}: тексты каталога изменились'


def test_catalog_values_are_filled_and_trimmed() -> None:
    """Пустая подпись хуже отсутствующей: она выглядит как сломанный UI."""
    for locale, catalog in CATALOGS.items():
        for key, value in catalog.items():
            assert value.strip(), f'{locale}: пустое значение {key!r}'
            assert value == value.strip(), f'{locale}: пробелы по краям {key!r}'


def test_placeholders_match_across_locales() -> None:
    """Плейсхолдеры совпадают: иначе `format` упадёт или потеряет число."""
    for key in KEYS:
        assert set(_PLACEHOLDER.findall(CATALOGS['ru'][key])) == set(_PLACEHOLDER.findall(CATALOGS['en'][key])), (
            f'плейсхолдеры расходятся: {key}'
        )


def test_every_application_error_code_is_translated() -> None:
    """Новый код ошибки без подписи ломает тест, а не рендерится пустым."""
    missing = sorted(code for code in _error_codes() if f'errors.{code}' not in KEYS)
    assert not missing, f'нет переводов для кодов: {missing}'


def test_plural_picks_russian_three_forms_and_english_two() -> None:
    """RU различает 1/2–4/5+, EN — только 1 и остальное; число подставляется."""
    assert plural(1, 'chat.activity.attempts', 'ru') == '1 попытка'
    assert plural(2, 'chat.activity.attempts', 'ru') == '2 попытки'
    assert plural(5, 'chat.activity.attempts', 'ru') == '5 попыток'
    # Исключения 11–14 относятся к форме «много», а не к «одна».
    assert plural(11, 'chat.activity.attempts', 'ru') == '11 попыток'
    assert plural(21, 'chat.activity.attempts', 'ru') == '21 попытка'

    assert plural(1, 'chat.activity.attempts', 'en') == '1 attempt'
    assert plural(2, 'chat.activity.attempts', 'en') == '2 attempts'
    assert plural(0, 'chat.activity.attempts', 'en') == '0 attempts'


def test_plural_forms_exist_in_both_locales() -> None:
    """Формы — обычные ключи каталога, поэтому паритет RU/EN проверяется тем же тестом."""
    for base in (
        'chat.activity.attempts',
        'chat.activity.active_many',
        'chat.activity.active_many_short',
        'chat.activity.active_checks',
        'chat.activity.done_many',
        'chat.activity.done_many_short',
        'chat.activity.retry_suffix',
        'chat.fork_group.branches',
    ):
        for suffix in ('one', 'few', 'many'):
            key = f'{base}.{suffix}'
            assert key in CATALOGS['ru'], key
            assert key in CATALOGS['en'], key


def test_unknown_key_fails_fast() -> None:
    """Неизвестный ключ — ошибка программиста, а не пустая строка в UI."""
    with pytest.raises(KeyError):
        t('nav.missing')
    with pytest.raises(KeyError):
        resolve('nav.missing')


def test_translate_error_hides_unknown_server_message() -> None:
    """Известный код переводится, неизвестный — общее сообщение, а не серверный текст."""
    assert translate_error('too_many_attempts', 'en') == CATALOGS['en']['errors.too_many_attempts']
    assert translate_error('too_many_attempts') == CATALOGS['ru']['errors.too_many_attempts']
    assert translate_error('future_code', 'en', message='Серверное сообщение') == CATALOGS['en']['errors.internal']
    assert translate_error('', 'ru', message='Серверное сообщение') == CATALOGS['ru']['errors.internal']
    assert translate_error('future_code', 'en') == CATALOGS['en']['errors.internal']


def test_error_hint_prefers_reason_then_code_then_empty() -> None:
    """Подсказка конкретизирует причину, иначе даёт совет по коду, иначе молчит."""
    assert (
        error_hint('provider_unavailable', 'en', reason='invalid_key')
        == CATALOGS['en']['error_reasons.provider_unavailable_invalid_key']
    )
    assert (
        error_hint('provider_unavailable', 'ru', reason='unknown') == CATALOGS['ru']['error_hints.provider_unavailable']
    )
    assert error_hint('too_many_attempts', 'ru') == CATALOGS['ru']['error_hints.too_many_attempts']
    assert error_hint('future_code', 'ru') == ''


def test_catalog_for_falls_back_to_default_locale() -> None:
    """Известная локаль даёт копию своего каталога, неизвестная — RU."""
    assert catalog_for('en') == CATALOGS['en']
    assert catalog_for('de') == CATALOGS['ru']
    copy = catalog_for('ru')
    copy['nav.today'] = 'изменено'
    assert CATALOGS['ru']['nav.today'] != 'изменено', 'состояние сессии не должно мутировать общий каталог'


def test_format_datetime_uses_explicit_months() -> None:
    """Названия месяцев не зависят от локали процесса."""
    assert format_datetime(_MOMENT, 'ru') == '14 ноября, 13:30'
    assert format_datetime(_MOMENT, 'en') == 'November 14, 13:30'
    assert format_date(_MOMENT, 'ru') == '14 ноября 2026'
    assert format_date(_MOMENT, 'en') == 'November 14, 2026'
    assert format_datetime(None, 'en') == ''
    assert format_date(None) == ''


def test_format_short_datetime_replaces_strftime_drop_in() -> None:
    """Компактная RU-форма совпадает с текущим `%d.%m %H:%M` без смены вида."""
    assert format_short_datetime(_MOMENT, 'ru') == _MOMENT.strftime('%d.%m %H:%M')
    assert format_short_datetime(_MOMENT, 'en') == 'Nov 14, 13:30'


def test_state_switches_locale_and_messages() -> None:
    """Зеркало стартует с RU, переключается на EN и игнорирует неизвестную локаль."""
    state = I18nState(_reflex_internal_init=True, init_substates=False)  # ty: ignore[unknown-argument]  # внутренние флаги Reflex State в тестах
    assert state.locale == DEFAULT_LOCALE
    assert state.messages == CATALOGS['ru']

    state.apply_locale('en')
    assert state.locale == 'en'
    assert state.messages == CATALOGS['en']
    assert state.is_english is True

    state.apply_locale('de')
    assert state.locale == 'en', 'неизвестная локаль не должна менять состояние'


def test_messages_is_a_bounded_json_primitive() -> None:
    """Словарь уходит в состояние сессии: только строки и разумный размер."""
    payload = json.dumps(CATALOGS['ru'], ensure_ascii=False).encode('utf-8')
    assert all(isinstance(key, str) and isinstance(value, str) for key, value in CATALOGS['ru'].items())
    # Бюджет ограничивает объём состояния: 1513 ключей — это 125.0 КБ компактного
    # JSON и 128.1 КБ состояния при пороге 130 КБ. Когда запас кончится, каталог
    # делим на группы, а не поднимаем порог.
    groups = (
        'settings.auto_',
        'chat.attachments.',
        'chat.compact_draft.',
        'chat.inspector.context_',
    )
    extra = {k: v for k, v in CATALOGS['ru'].items() if k.startswith(groups)}
    assert len(json.dumps(extra, ensure_ascii=False).encode()) < 14_000
    assert len(payload) < 130_000, f'каталог вырос до {len(payload)} байт: делите на группы'


def test_t_compiles_to_dictionary_index() -> None:
    """`t()` — реактивный Var: в JS это обращение к словарю состояния, не константа."""
    expression = t('nav.today')._js_expr
    assert 'messages_rx_state_' in expression
    assert '?.["nav.today"]' in expression


def test_locale_label_keys_match_locales() -> None:
    """Подписи языков заданы одним словарём на набор локалей реестра."""
    from src.ui_reflex.i18n.catalog import LOCALE_LABEL_KEYS  # noqa: PLC0415 - проверяем публичный реестр

    assert set(LOCALE_LABEL_KEYS) == set(LOCALES)
    for code, label_key in LOCALE_LABEL_KEYS.items():
        assert label_key in KEYS
        assert CATALOGS[code][label_key].strip()


def test_error_payload_carries_code_without_localized_text() -> None:
    """Конверт события несёт код и серверное сообщение, но не локализованный текст."""
    error = ForbiddenError('Серверный текст')
    payload = error.to_payload()
    envelope = EventEnvelope(
        event_id='evt-1',
        run_id='run-1',
        conversation_id='conv-1',
        seq=0,
        kind=EventKind.TOOL_ERROR,
        payload=payload,
    )
    serialized = json.dumps(envelope.to_dict(), ensure_ascii=False)
    assert set(payload) == {'code', 'message'}
    assert payload['code'] == 'forbidden'
    assert CATALOGS['en']['errors.forbidden'] not in serialized
    assert 'errors.forbidden' not in serialized
