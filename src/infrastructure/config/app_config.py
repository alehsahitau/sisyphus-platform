"""Базовый слой конфигурации приложения.

Модуль предоставляет переиспользуемый фундамент для конфигов любого сервиса:
абстрактный `BaseAppConfig` (источники значений, профили, кэш, безопасный дамп)
и `ConfigSection` для вложенных секций.

Приоритет источников (от высшего к низшему):
    1. аргументы конструктора (`Config.load(debug=True)`);
    2. переменные окружения;
    3. dotenv-файлы (`environment/.env`, `environment/.env.<profile>`,
       `environment/.env.local` — вне `prod`);
    4. файлы конфигурации (`*.toml` / `*.yaml` / `*.json`) из `config_files`;
    5. файлы секретов из `secrets_dir` (например, `/run/secrets`).

Набор dotenv-файлов приходит из `resolve_env_files`: один список на оба
загрузчика (этот класс и `load_env_file`), привязанный к корню репозитория, а не
к текущему каталогу — иначе worker, запущенный из другого каталога, терял бы
настройки стенда молча.

Example:
    ```python
    from pydantic import Field, SecretStr
    from src.infrastructure.config.app_config import BaseAppConfig, ConfigSection


    class DatabaseSection(ConfigSection):
        '''Параметры подключения к БД.'''

        dsn: SecretStr
        pool_size: int = 5


    class SisyphusConfig(BaseAppConfig):
        '''Конфиг приложения Sisyphus.'''

        model_config = BaseAppConfig.build_config(env_prefix='SIS_')
        config_files = ('config/sisyphus.toml',)

        db: DatabaseSection
        debug: bool = False

        def check_invariants(self) -> None:
            if self.is_production and self.debug:
                raise ValueError('debug запрещён в production')


    config = SisyphusConfig.load()  # кэшируется на класс
    ```
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
from abc import ABC, abstractmethod
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, ClassVar, Self, cast

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    JsonConfigSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
    YamlConfigSettingsSource,
)

from src.infrastructure.config.env import PROFILE_ENV_VAR, repo_root, resolve_env_files
from src.infrastructure.config.secrets import decrypt_value, is_encrypted
from src.infrastructure.masking.masker import mask_data

_log = logging.getLogger(__name__)

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping

    from pydantic_settings import PydanticBaseSettingsSource

#: Переменная окружения, определяющая профиль запуска.
DEFAULT_PROFILE_ENV_VAR: str = PROFILE_ENV_VAR

#: Переменная окружения, переопределяющая каталог поиска файлов конфигурации.
DEFAULT_BASE_DIR_ENV_VAR: str = 'APP_CONFIG_DIR'

#: Разделитель вложенных ключей в env (`APP_DB__POOL_SIZE=10`).
NESTED_DELIMITER: str = '__'

#: Заглушка вместо значений, помеченных как секретные.
SECRET_PLACEHOLDER: str = '***'  # noqa: S105 - плейсхолдер маскирования, не секрет

#: Кэш экземпляров: один провалидированный конфиг на класс.
_INSTANCES: dict[type[BaseAppConfig], BaseAppConfig] = {}

#: Признак, что предупреждение о `APP_ENV` из dotenv-файла уже выдано: источник
#: создаётся на каждый класс конфига, поэтому без флага событие повторялось бы.
_PROFILE_IN_FILE_WARNED: set[str] = set()


def clear_config_cache() -> None:
    """Сбросить кэш всех `BaseAppConfig` (изоляция тестов/перезагрузка профиля).

    Нужен, когда тест меняет env (`DATABASE_URL`, `APP_ENV`) между созданиями
    контейнера: иначе закэшированный конфиг прошлого теста «протекает» в
    следующий и, например, Postgres-контейнер собирается с in-memory DSN.
    """
    _INSTANCES.clear()
    # Профиль из dotenv-файла предупреждает один раз на процесс: тест должен
    # видеть событие независимо от предыдущего теста.
    _PROFILE_IN_FILE_WARNED.clear()


class Environment(StrEnum):
    """Профили запуска приложения."""

    LOCAL = 'local'
    TEST = 'test'
    PROD = 'prod'


def detect_profile(env_var: str = DEFAULT_PROFILE_ENV_VAR) -> Environment:
    """Определить профиль запуска по переменной окружения.

    Единая точка чтения `APP_ENV` для всего приложения: логирование и конфиги
    не должны расходиться в трактовке профиля.

    Args:
        env_var: Имя переменной окружения с профилем.

    Returns:
        Распознанный профиль; при пустом или неизвестном значении — `LOCAL`.
    """
    raw = os.getenv(env_var, '').strip().lower()
    if not raw:
        return Environment.LOCAL
    try:
        return Environment(raw)
    except ValueError as exc:
        # Тихий откат в `local` отключал бы prod-инварианты (TLS-проверки,
        # маскирование, формат логов). Опечатка должна падать на старте.
        allowed = ', '.join(item.value for item in Environment)
        msg = f'Неизвестный профиль {env_var}={raw!r}; допустимо: {allowed}'
        raise ValueError(msg) from exc


class _ProfileAwareDotEnvSource(DotEnvSettingsSource):
    """Dotenv-источник, который не принимает `APP_ENV` из файла.

    Профиль выбирает набор dotenv-файлов до их чтения. Значение `APP_ENV` из
    `environment/.env.local` зафиксировало бы профиль раньше, чем выбран
    `environment/.env.<profile>`, поэтому файл не задаёт профиль: его задаёт
    только процесс (shell, compose, Docker `ENV`, CI).
    """

    def __call__(self) -> dict[str, Any]:
        """Прочитать пары dotenv без поля профиля.

        Returns:
            Значения файлов по именам полей модели, кроме `app_env`.
        """
        # Расшифровка секретов — на уровне полей модели: dotenv-источник отдаёт
        # значения чужих ключей стенда, и глобальный проход падал бы на секрете
        # другого профиля/стенда.
        data = super().__call__()
        for key in tuple(data):
            if key.strip().lower() == DEFAULT_PROFILE_ENV_VAR.lower():
                data.pop(key)
                if 'app_env' not in _PROFILE_IN_FILE_WARNED:
                    _PROFILE_IN_FILE_WARNED.add('app_env')
                    _log.warning(
                        'APP_ENV из dotenv-файла проигнорирован: профиль задаёт процесс',
                        extra={'code': 'app_env_in_file'},
                    )
        return data


def _decrypt_model_fields(model: BaseModel, *, env_prefix: str = '') -> None:
    """Расшифровать `enc:`-значения строковых полей модели.

    Шифротекст приходит из env-файла или из окружения контейнера. Расшифровка
    на уровне полей не трогает чужие переменные процесса: глобальный проход
    падал бы на секрете, зашифрованном другим ключом. Имя переменной в ошибке
    важнее имени поля: читатель должен знать, что исправлять в окружении.

    Raises:
        SecretsKeyMissingError: Есть шифротекст, но `APPLICATION_KEY` не задан.
        SecretsDecryptError: Ключ не подходит.
    """
    for name in type(model).model_fields:
        label = f'{env_prefix}{name}'.upper() if env_prefix else name
        value = getattr(model, name, None)
        if isinstance(value, str) and is_encrypted(value):
            object.__setattr__(model, name, decrypt_value(value, name=label))
        elif isinstance(value, SecretStr):
            raw = value.get_secret_value()
            if is_encrypted(raw):
                object.__setattr__(model, name, SecretStr(decrypt_value(raw, name=label)))


def _collect_env_values(model_cls: type[BaseModel], prefix: str, env: Mapping[str, str]) -> dict[str, Any]:
    """Разложить плоский снимок env по полям модели и вложенным секциям.

    Имена вложенных секций используют разделитель `__`, как в
    `pydantic-settings`; секция попадает в результат только если в снимке есть
    хотя бы одно её поле, иначе действуют дефолты модели.
    """
    values: dict[str, Any] = {}
    for name, field in model_cls.model_fields.items():
        if name == 'app_env':
            continue
        annotation = field.annotation
        if isinstance(annotation, type) and issubclass(annotation, BaseModel):
            nested = _collect_env_values(annotation, f'{prefix}{name}__', env)
            if nested:
                values[name] = nested
            continue
        env_key = f'{prefix}{name}'.upper()
        if env_key in env:
            values[name] = env[env_key]
    return values


class ConfigSection(BaseModel):
    """База для вложенных секций конфигурации.

    Секции неизменяемы и запрещают неизвестные поля: опечатка в ключе
    приводит к ошибке валидации, а не к молча проигнорированному значению.
    """

    model_config = ConfigDict(
        frozen=True,
        extra='forbid',
        validate_default=True,
        populate_by_name=True,
        str_strip_whitespace=True,
    )

    #: Префикс env-имён для сообщений об ошибках расшифровки секции.
    env_name_prefix: ClassVar[str] = ''

    @model_validator(mode='after')
    def _decrypt_secret_fields(self) -> Self:
        """Расшифровать секретные поля секции до проверок родителя."""
        _decrypt_model_fields(self, env_prefix=type(self).env_name_prefix)
        return self


#: Значения env-флага, которые считаются включёнными.
TRUTHY_VALUES: frozenset[str] = frozenset({'1', 'true', 'yes', 'on'})

#: Значения env-флага, которые считаются выключенными.
FALSY_VALUES: frozenset[str] = frozenset({'0', 'false', 'no', 'off'})


def parse_env_bool(
    value: str,
    *,
    default: bool = False,
    strict: bool = True,
    name: str | None = None,
) -> bool:
    """Разобрать булев env-флаг по единому правилу.

    Args:
        value: Сырое значение переменной; пустое означает `default`.
        default: Результат для пустого значения.
        strict: Поднимать ошибку для нераспознанного значения; `False`
            сохраняет прежнее поведение «не истина — значит ложь».
        name: Имя переменной для текста ошибки.

    Returns:
        Разобранное булево значение.

    Raises:
        ValueError: Значение не входит в `TRUTHY_VALUES`/`FALSY_VALUES` при `strict=True`.
    """
    raw = value.strip().lower()
    if not raw:
        return default
    if raw in TRUTHY_VALUES:
        return True
    if raw in FALSY_VALUES:
        return False
    if not strict:
        return default
    allowed = ', '.join((*sorted(TRUTHY_VALUES), *sorted(FALSY_VALUES)))
    label = name or 'значение'
    raise ValueError(f'{label}: ожидался булев флаг ({allowed}), получено {value!r}')


class BaseAppConfig(BaseSettings, ABC):
    """Абстрактный конфиг приложения.

    Наследник обязан реализовать `check_invariants` — кросс-полевые проверки,
    которые выполняются автоматически после валидации.

    Точки расширения (переопределяются как атрибуты класса):
        config_files: Пути к файлам конфигурации; формат определяется расширением.
        env_files: Признак dotenv-источника и базовое имя файла стенда; фактический
            набор (профиль, локальный оверлей, legacy) собирает `resolve_env_files`.
        env_base_dir: Каталог, от которого разрешаются `env_files` (корень репозитория).
        use_profile_env_files: Добавлять ли профильные варианты dotenv-файлов.
        base_dir: Каталог, относительно которого разрешаются относительные пути.
        profile_env_var: Имя переменной окружения с профилем.
        secret_field_names: Имена полей, значения которых маскируются в `safe_dump`.

    Attributes:
        app_env: Активный профиль запуска.
    """

    config_files: ClassVar[tuple[str, ...]] = ()
    env_files: ClassVar[tuple[str, ...]] = ('environment/.env',)
    env_base_dir: ClassVar[Path] = repo_root()
    use_profile_env_files: ClassVar[bool] = True
    base_dir: ClassVar[Path | None] = None
    profile_env_var: ClassVar[str] = DEFAULT_PROFILE_ENV_VAR
    secret_field_names: ClassVar[frozenset[str]] = frozenset({'password', 'secret', 'token', 'api_key', 'dsn'})

    model_config = SettingsConfigDict(
        env_nested_delimiter=NESTED_DELIMITER,
        env_file_encoding='utf-8',
        case_sensitive=False,
        extra='ignore',
        frozen=True,
        validate_default=True,
    )

    # Профиль читается из окружения при создании экземпляра: `env_prefix` наследников
    # превращает `APP_ENV` в `PHOENIX_APP_ENV`/`LLM_APP_ENV`, поэтому обычный env-источник
    # поле не заполняет. Явное значение (kwargs/toml/<PREFIX>_APP_ENV) важнее default_factory.
    app_env: Environment = Field(default_factory=detect_profile)

    # Extends

    @abstractmethod
    def check_invariants(self) -> None:
        """Проверить кросс-полевые инварианты конфига.

        Вызывается автоматически после валидации полей. Реализация должна
        поднимать `ValueError` при нарушении бизнес-правил (например,
        `debug=True` в production).

        Raises:
            ValueError: Если конфигурация внутренне противоречива.
        """

    @classmethod
    def build_config(cls, **overrides: Any) -> SettingsConfigDict:
        """Собрать `model_config` наследника поверх базовых настроек.

        Args:
            overrides: Ключи `SettingsConfigDict`, которые нужно переопределить
                (например, `env_prefix='SIS_'` или `secrets_dir='/run/secrets'`).

        Returns:
            Готовый `SettingsConfigDict` для присваивания в `model_config`.
        """
        return SettingsConfigDict(**{**cls.model_config, **overrides})

    # Loads

    @classmethod
    def load(cls, **overrides: Any) -> Self:
        """Вернуть экземпляр конфига, кэшированный на уровне класса.

        Args:
            overrides: Явные значения полей. При непустом наборе кэш не
                используется и не заполняется — удобно для тестов.

        Returns:
            Провалидированный экземпляр конфига.

        Raises:
            TypeError: Если класс абстрактный (не реализован `check_invariants`).
        """
        if getattr(cls, '__abstractmethods__', frozenset()):
            missing = ', '.join(sorted(cls.__abstractmethods__))
            raise TypeError(f'{cls.__name__} абстрактный, не реализовано: {missing}')

        if overrides:
            return cls(**overrides)

        cached = _INSTANCES.get(cls)
        if cached is None:
            cached = cls()
            _INSTANCES[cls] = cached
            _log.debug('конфигурация загружена', extra={'config': cls.__name__})
        return cast('Self', cached)

    @classmethod
    def reload(cls, **overrides: Any) -> Self:
        """Сбросить кэш и перечитать конфиг из источников.

        Args:
            overrides: Явные значения полей для нового экземпляра.

        Returns:
            Новый экземпляр конфига.
        """
        _INSTANCES.pop(cls, None)
        return cls.load(**overrides) if overrides else cls.load()

    @classmethod
    def current_profile(cls) -> str:
        """Вернуть профиль запуска из окружения.

        Returns:
            Значение `profile_env_var` в нижнем регистре либо `local`.
        """
        return detect_profile(cls.profile_env_var).value

    @classmethod
    def resolve_base_dir(cls) -> Path:
        """Вернуть каталог для разрешения относительных путей.

        Returns:
            `base_dir` класса, либо путь из `APP_CONFIG_DIR`, либо корень
            репозитория (как у dotenv-файлов) — запуск из другого cwd не
            теряет TOML поставки и профильные оверлеи.
        """
        if cls.base_dir is not None:
            return Path(cls.base_dir)
        configured = os.getenv(DEFAULT_BASE_DIR_ENV_VAR, '').strip()
        if configured:
            return Path(configured)
        return repo_root()

    @classmethod
    def from_env_mapping(
        cls,
        env: Mapping[str, str],
        *,
        app_env: Environment | str | None = None,
    ) -> Self:
        """Собрать и провалидировать конфиг из снимка env без чтения источников.

        Нужен preflight'у: он проверяет переданное окружение стенда, а не
        случайные переменные процесса/файлы хоста. Вложенные секции собираются
        по разделителю `__`; неизвестные ключи игнорируются, как и в обычном
        env-источнике. Значения проходят те же pydantic-валидаторы и
        `check_invariants()`, что и при обычной загрузке.

        Args:
            env: Снимок переменных окружения (`KEY: value`).
            app_env: Явный профиль запуска; по умолчанию `local`.

        Returns:
            Провалидированный экземпляр конфига.

        Raises:
            ValueError: Значения или инварианты конфигурации нарушены.
        """
        upper = {str(key).strip().upper(): value for key, value in env.items()}
        prefix = str(cls.model_config.get('env_prefix', '') or '')
        values = _collect_env_values(cls, prefix, upper)
        if app_env is not None:
            values['app_env'] = app_env
        elif raw_profile := upper.get('APP_ENV', '').strip():
            values['app_env'] = raw_profile
        else:
            values['app_env'] = Environment.LOCAL.value
        return cls.model_validate(values)

    # Sources

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Определить порядок источников значений.

        Args:
            settings_cls: Класс настроек, для которого собираются источники.
            init_settings: Значения, переданные в конструктор.
            env_settings: Переменные окружения.
            dotenv_settings: Стандартный dotenv-источник (заменяется профильным).
            file_secret_settings: Файлы секретов из `secrets_dir`.

        Returns:
            Кортеж источников в порядке убывания приоритета.
        """
        del dotenv_settings

        env_paths = cls._env_paths()
        sources: list[PydanticBaseSettingsSource] = [init_settings, env_settings]

        if env_paths:
            sources.append(_ProfileAwareDotEnvSource(settings_cls, env_file=env_paths))

        sources.extend(cls._file_sources(settings_cls))
        sources.append(file_secret_settings)
        return tuple(sources)

    @classmethod
    def _env_paths(cls) -> list[Path]:
        """Вернуть dotenv-файлы класса в порядке возрастания приоритета.

        Путь якорится к `env_base_dir` (корень репозитория), а не к
        `resolve_base_dir()`: `APP_CONFIG_DIR=config` переключает каталог
        TOML-файлов, но не прячет настройки стенда. Пустой `env_files` отключает
        dotenv-источник целиком — так тексты поставки не зависят от стенда.

        Returns:
            Существующие файлы; пустой список, если dotenv для класса отключён
            или файлов нет (работают переменные процесса и TOML).
        """
        if not cls.env_files:
            return []
        if not cls.use_profile_env_files:
            return [path for path in (cls.env_base_dir / Path(name) for name in cls.env_files) if path.is_file()]
        return list(resolve_env_files(cls.current_profile(), base_dir=cls.env_base_dir))

    @classmethod
    def _file_sources(cls, settings_cls: type[BaseSettings]) -> list[PydanticBaseSettingsSource]:
        """Собрать источники из файлов конфигурации.

        Порядок разворачивается: `_existing_paths` возвращает пути в порядке
        возрастания приоритета (базовый файл, затем профильный), а pydantic-settings
        считает главным тот источник, который стоит в кортеже раньше. Без разворота
        `config/app.prod.toml` молча проигрывал бы `config/app.toml`.

        Args:
            settings_cls: Класс настроек, для которого создаются источники.

        Returns:
            Список источников в порядке убывания приоритета.

        Raises:
            ValueError: Если расширение файла не поддерживается.
        """
        sources: list[PydanticBaseSettingsSource] = []
        for path in reversed(cls._existing_paths(cls.config_files, profile_variants=True)):
            suffix = path.suffix.lower()
            if suffix == '.toml':
                sources.append(TomlConfigSettingsSource(settings_cls, toml_file=path))
            elif suffix in {'.yaml', '.yml'}:
                sources.append(YamlConfigSettingsSource(settings_cls, yaml_file=path))
            elif suffix == '.json':
                sources.append(JsonConfigSettingsSource(settings_cls, json_file=path))
            else:
                raise ValueError(f'Неподдерживаемый формат конфигурации: {path}')
        return sources

    @classmethod
    def _existing_paths(cls, names: Iterable[str | Path], *, profile_variants: bool) -> list[Path]:
        """Развернуть имена файлов в существующие пути с учётом профиля.

        Args:
            names: Базовые имена или пути файлов.
            profile_variants: Добавлять ли профильные варианты
                (`app.toml` -> `app.prod.toml`, `.env` -> `.env.prod`, `.env.local`).

        Returns:
            Существующие пути в порядке возрастания приоритета.
        """
        base = cls.resolve_base_dir()
        profile = cls.current_profile()
        candidates: list[Path] = []

        for name in names:
            path = Path(name)
            candidates.append(path)
            if not profile_variants:
                continue
            if path.suffix and path.suffix != f'.{profile}':
                candidates.append(path.with_suffix(f'.{profile}{path.suffix}'))
            else:
                candidates.append(Path(f'{path}.{profile}'))
                candidates.append(Path(f'{path}.local'))

        resolved: list[Path] = []
        for candidate in candidates:
            path = candidate if candidate.is_absolute() else base / candidate
            if path.is_file() and path not in resolved:
                resolved.append(path)
            else:
                _log.debug('файл конфигурации не найден или уже учтён', extra={'path': str(path)})
        return resolved

    # Validation

    @classmethod
    def validate_toml_keys(cls, allowed: frozenset[str] | None = None) -> None:
        """Отклонить неизвестные ключи верхнего уровня в TOML-файлах конфига.

        Корневой `model_config` использует `extra='ignore'`, иначе dotenv-источник
        приносил бы в модель все ключи `.env`. Из-за этого опечатка в имени
        секции TOML молча игнорировалась. Источники значений не меняются: здесь
        проверяется только разметка файла, а вложенные секции и так `forbid`.
        Вызывается из `_validate_markup`, поэтому действует для любого
        наследника `BaseAppConfig` без отдельного подключения.

        Args:
            allowed: Допустимые имена полей верхнего уровня; по умолчанию —
                поля самой модели.

        Raises:
            ValueError: В TOML есть ключ, которого нет в модели.
        """
        names = allowed if allowed is not None else frozenset(cls.model_fields)
        for path in cls._existing_paths(cls.config_files, profile_variants=True):
            if path.suffix.lower() != '.toml':
                continue
            data = tomllib.loads(path.read_text(encoding='utf-8'))
            unknown = sorted(set(data) - names)
            if unknown:
                raise ValueError(f'{path}: неизвестные ключи конфигурации: {", ".join(unknown)}')

    @model_validator(mode='before')
    @classmethod
    def _validate_markup(cls, data: Any) -> Any:
        """Проверить разметку TOML до валидации полей.

        Проверка идёт в `before`, а не в `after`: опечатка в имени секции должна
        падать первой, даже если сам конфиг невалиден по обязательным полям —
        иначе сообщение уводит к «нет секции», а не к «нет такого ключа».

        Args:
            data: Значения, пришедшие из источников.

        Returns:
            Исходные значения без изменений.
        """
        cls.validate_toml_keys()
        return data

    @model_validator(mode='after')
    def _apply_invariants(self) -> Self:
        """Выполнить пользовательские инварианты после валидации полей.

        Returns:
            Тот же экземпляр конфига.
        """
        prefix = str(type(self).model_config.get('env_prefix', '') or '')
        _decrypt_model_fields(self, env_prefix=prefix)
        self.check_invariants()
        return self

    # Utils

    @property
    def profile(self) -> Environment:
        """Активный профиль запуска.

        Returns:
            Значение `app_env`.
        """
        return self.app_env

    @property
    def is_production(self) -> bool:
        """Признак production-профиля: единственный такой профиль — `prod`.

        Returns:
            `True`, если профиль равен `prod`.
        """
        return self.app_env == Environment.PROD

    def safe_dump(self) -> dict[str, Any]:
        """Вернуть дамп конфига, пригодный для логов.

        `SecretStr` уже скрыт самим pydantic, поля из `secret_field_names`
        заменяются заглушкой, остальные значения проходят через маскирование PII.

        Returns:
            Словарь без чувствительных значений.
        """
        return self._mask_mapping(self.model_dump(mode='json'))

    def _mask_mapping(self, data: dict[str, Any]) -> dict[str, Any]:
        """Рекурсивно замаскировать словарь конфигурации.

        Args:
            data: Дамп конфига или его вложенной секции.

        Returns:
            Копия словаря с замаскированными значениями.
        """
        masked: dict[str, Any] = {}
        for key, value in data.items():
            if self._is_secret_key(key):
                masked[key] = SECRET_PLACEHOLDER
            elif isinstance(value, dict):
                masked[key] = self._mask_mapping(value)
            else:
                masked[key] = mask_data(value)
        return masked

    def _is_secret_key(self, key: str) -> bool:
        """Проверить, относится ли ключ к секретным.

        Однословные маркеры сравниваются с целыми сегментами имени, а не как
        подстрока: иначе маркер `token` скрывал `max_tokens`, а в дампе конфига
        терялась отладочно полезная настройка.

        Args:
            key: Имя поля конфигурации.

        Returns:
            `True`, если имя совпадает с маркером из `secret_field_names`.
        """
        lowered = key.lower()
        segments = {part for part in re.split(r'[^a-z0-9]+', lowered) if part}
        for marker in self.secret_field_names:
            parts = [part for part in re.split(r'[^a-z0-9]+', marker.lower()) if part]
            if len(parts) == 1:
                if parts[0] in segments:
                    return True
            elif marker.lower() in lowered:
                return True
        return False

    def __repr__(self) -> str:
        """Безопасное представление конфига.

        Returns:
            Строка с замаскированными значениями.
        """
        return f'{type(self).__name__}({self.safe_dump()})'

    __str__ = __repr__
