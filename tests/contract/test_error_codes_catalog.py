"""Контракт каталога i18n с закрытыми реестрами кодов ошибок.

Каталог обязан покрывать не только иерархию `ApplicationError`, но и коды
терминального события запуска, HTTP-границы, отказов записи и инструментов:
иначе новый машинный код доходит до пользователя как техническая строка.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from src.application.errors import API_BOUNDARY_ERROR_CODES, SPEECH_REJECTED_CODES, ApplicationError
from src.application.events import RUN_TERMINAL_ERROR_CODES
from src.application.i18n import flatten_catalog, validate_catalogs
from src.application.tool_events import ERROR_CODES
from src.infrastructure.agent_runtime.stream_helpers import PROVIDER_UNAVAILABLE_REASONS
from src.infrastructure.config.i18n import I18nConfig

_ROOT = Path(__file__).resolve().parents[2]
_LOCALES = ('ru', 'en')


def _catalogs() -> dict[str, dict[str, str]]:
    """Прочитать оба поставленных каталога в плоские ключи."""
    catalogs: dict[str, dict[str, str]] = {}
    for locale in _LOCALES:
        data = tomllib.loads((_ROOT / 'config' / 'i18n' / f'{locale}.toml').read_text(encoding='utf-8'))
        catalogs[locale] = flatten_catalog(locale, data['catalogs'][locale])
    return catalogs


def _application_error_codes() -> set[str]:
    """Все машинные коды иерархии `ApplicationError`."""
    codes: set[str] = set()
    pending: list[type[ApplicationError]] = [ApplicationError]
    while pending:
        current = pending.pop()
        codes.add(current.code)
        pending.extend(current.__subclasses__())
    return codes


def test_error_codes_catalog_covers_all_registries() -> None:
    """Каждый код из реестров запуска, API и речи имеет `errors.<code>` в RU и EN."""
    catalogs = _catalogs()
    required = (
        _application_error_codes()
        | set(SPEECH_REJECTED_CODES)
        | set(RUN_TERMINAL_ERROR_CODES)
        | set(API_BOUNDARY_ERROR_CODES)
    )

    for locale, catalog in catalogs.items():
        missing = sorted(code for code in required if f'errors.{code}' not in catalog)
        assert not missing, f'{locale}: нет переводов для кодов: {missing}'


def test_tool_error_catalog_covers_all_tool_codes() -> None:
    """Каждый код ошибки инструмента имеет `chat.tool_error.<code>` в RU и EN."""
    catalogs = _catalogs()

    for locale, catalog in catalogs.items():
        missing = sorted(code for code in ERROR_CODES if f'chat.tool_error.{code}' not in catalog)
        assert not missing, f'{locale}: нет подписей для ошибок инструментов: {missing}'


def test_provider_unavailable_reasons_have_localized_text() -> None:
    """Каждая причина недоступности провайдера переведена в `error_reasons`."""
    catalogs = _catalogs()
    required = {f'error_reasons.provider_unavailable_{reason}' for reason in PROVIDER_UNAVAILABLE_REASONS}

    for locale, catalog in catalogs.items():
        missing = sorted(key for key in required if key not in catalog)
        assert not missing, f'{locale}: нет причин недоступности провайдера: {missing}'


def test_shipped_catalogs_pass_i18n_config_invariants() -> None:
    """Паритет, плейсхолдеры и полнота кодов проверяются тем же валидатором, что на старте."""
    catalogs = _catalogs()

    validate_catalogs(catalogs)
    I18nConfig.model_construct(catalogs=catalogs).check_invariants()
