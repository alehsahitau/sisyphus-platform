"""Каталоги подписей интерфейса из `config/i18n/*.toml`.

Тексты — данные поставки, а не настройка стенда: читаются ровно два файла
(`ru.toml`, `en.toml`) из корня репозитория. Env, dotenv, `secrets_dir` и
профильные оверлеи отключены намеренно: иначе `SISYPHUS_I18N_*` или
`ru.prod.toml` молча подменили бы каталог на одном стенде. Файлы обязательны;
рассинхрон ключей, плейсхолдеров или пропуск `errors.<code>` — падение на старте,
а не пустая подпись в интерфейсе.

В файле ключ — последний сегмент таблицы (`[catalogs.ru.nav]` + `today =
"Сегодня"`), а ридер складывает секции в плоские ключи `nav.today`: так
имена читаются в файле и остаются строкой в коде. Точка внутри имени ключа
отклоняется — иначе рядом с секциями снова появляется скрытая вложенность.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self

from pydantic import ValidationError, field_validator
from pydantic_settings import TomlConfigSettingsSource

from src.application.errors import (
    API_BOUNDARY_ERROR_CODES,
    SPEECH_REJECTED_CODES,
    ApplicationError,
)
from src.application.events import RUN_TERMINAL_ERROR_CODES
from src.application.i18n import flatten_catalog, validate_catalogs
from src.application.identity.user_locale import DEFAULT_LOCALE
from src.infrastructure.config.app_config import BaseAppConfig
from src.infrastructure.config.env import repo_root

if TYPE_CHECKING:
    from pydantic_settings import BaseSettings, PydanticBaseSettingsSource

__all__ = ['I18nCatalogError', 'I18nConfig']

#: Каталоги лежат рядом с кодом, поэтому база не зависит от cwd и `APP_CONFIG_DIR`.


class I18nCatalogError(RuntimeError):
    """Каталог i18n не загружен: битый TOML, рассинхрон ключей или плейсхолдеров."""


def _application_error_codes() -> set[str]:
    """Собрать машинные коды всей иерархии `ApplicationError`."""
    codes: set[str] = set()
    pending: list[type[ApplicationError]] = [ApplicationError]
    while pending:
        current = pending.pop()
        codes.add(current.code)
        pending.extend(current.__subclasses__())
    return codes


def _required_error_codes() -> set[str]:
    """Объединить коды ошибок всех закрытых реестров, которые видит пользователь."""
    return (
        _application_error_codes()
        | set(SPEECH_REJECTED_CODES)
        | set(RUN_TERMINAL_ERROR_CODES)
        | set(API_BOUNDARY_ERROR_CODES)
    )


def _describe_validation_error(exc: ValidationError) -> str:
    """Сжать ошибку pydantic до сообщения, пригодного для старта процесса."""
    return '; '.join(f'{".".join(str(part) for part in item["loc"])}: {item["msg"]}' for item in exc.errors())


class I18nConfig(BaseAppConfig):
    """Каталоги RU/EN из двух TOML-файлов с секциями.

    Поле `catalogs` собирается слиянием `[catalogs.ru]` и `[catalogs.en]` из
    разных файлов: pydantic-settings объединяет вложенные словари источников, а
    не заменяет их целиком. Порядок локалей задаёт ридер, а не порядок файлов.
    """

    # `extra='forbid'` безопасен: источники env/dotenv удалены, поэтому чужая
    # секция верхнего уровня — опечатка, а не ключ `.env`, который нужно игнорировать.
    model_config = BaseAppConfig.build_config(env_prefix='SISYPHUS_I18N_', extra='forbid')
    config_files: ClassVar[tuple[str, ...]] = ('config/i18n/ru.toml', 'config/i18n/en.toml')
    base_dir: ClassVar[Path | None] = repo_root()
    env_files: ClassVar[tuple[str, ...]] = ()
    use_profile_env_files: ClassVar[bool] = False

    catalogs: dict[str, dict[str, str]]

    @field_validator('catalogs', mode='before')
    @classmethod
    def _flatten_catalogs(cls, value: Any) -> Any:
        """Развернуть секции TOML в плоские ключи `nav.today`.

        В файле ключ живёт последним сегментом таблицы
        (`[catalogs.ru.nav] today = ...`), а компоненты обращаются к нему по
        строке с точками. Точка внутри имени запрещена: иначе появляется
        скрытая вложенность, и непонятно, где кончается секция.
        """
        if not isinstance(value, dict):
            return value
        flattened: dict[str, dict[str, str]] = {}
        for locale, catalog in value.items():
            if not isinstance(catalog, dict):
                continue
            flattened[locale] = flatten_catalog(locale, catalog)
        return flattened

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Оставить только аргументы конструктора и два TOML-файла.

        Env и dotenv не участвуют: тексты не должны зависеть от стенда.
        Профильные варианты (`ru.prod.toml`, `ru.local`) не читаются.
        """
        del env_settings, dotenv_settings, file_secret_settings
        sources: list[PydanticBaseSettingsSource] = [init_settings]
        for path in reversed(cls._catalog_paths()):
            sources.append(TomlConfigSettingsSource(settings_cls, toml_file=path))
        return tuple(sources)

    @classmethod
    def _catalog_paths(cls) -> list[Path]:
        """Вернуть оба обязательных файла каталога.

        Raises:
            FileNotFoundError: Хотя бы один файл отсутствует; источник значений
                не должен молча исчезать, иначе каталог окажется пустым.
        """
        base = cls.resolve_base_dir()
        paths = [Path(name) if Path(name).is_absolute() else base / name for name in cls.config_files]
        missing = [path for path in paths if not path.is_file()]
        if missing:
            raise FileNotFoundError(f'не найдены обязательные файлы каталога i18n: {", ".join(map(str, missing))}')
        return paths

    @classmethod
    def load(cls, **overrides: Any) -> Self:
        """Загрузить каталоги и перевести ошибки чтения в понятное исключение.

        Raises:
            I18nCatalogError: TOML не разбирается или каталоги не прошли проверку.
            FileNotFoundError: Отсутствует обязательный файл каталога.
        """
        try:
            return super().load(**overrides)
        except tomllib.TOMLDecodeError as exc:
            raise I18nCatalogError(f'не удалось прочитать TOML каталога i18n: {exc}') from exc
        except ValidationError as exc:
            raise I18nCatalogError(f'каталоги i18n не прошли проверку: {_describe_validation_error(exc)}') from exc

    def check_invariants(self) -> None:
        """Проверить паритет локалей, плейсхолдеры и полноту кодов ошибок.

        Raises:
            ValueError: Локали не совпадают с `SUPPORTED_LOCALES`, ключи или
                плейсхолдеры расходятся, значение пустое, либо для кода из
                реестров ошибок нет записи `errors.<code>`.
        """
        validate_catalogs(self.catalogs)
        self._check_error_codes(self.catalogs[DEFAULT_LOCALE])

    def _check_error_codes(self, base: dict[str, str]) -> None:
        """Потребовать `errors.<code>` для всех машинных кодов ошибок.

        Raises:
            ValueError: Для кода нет перевода в базовой локали.
        """
        missing = sorted(code for code in _required_error_codes() if f'errors.{code}' not in base)
        if missing:
            raise ValueError(f'нет переводов для кодов ошибок: {missing}')
