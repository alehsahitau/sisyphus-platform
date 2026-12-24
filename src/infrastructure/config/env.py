"""Dotenv-файлы стенда из `environment/` для процессов приложения.

Процессы (`python -m src.bootstrap.entrypoints.worker`, `reflex run`) не читают
dotenv автоматически, поэтому без загрузчика `DATABASE_URL` и настройки worker'а
действовали бы только при явном экспорте. Каталог `environment/` отделяет
файлы стенда от файлов поставки: `.env.local.sample` и `.env.prod`
коммитятся, `.env.local` — личный файл разработчика и в git не попадает.

Приоритет (высокий → низкий): переменные процесса → `environment/.env.local`
(кроме `prod`) → `environment/.env.<APP_ENV>` → `environment/.env` → legacy
корневой `.env`. Один список файлов (`resolve_env_files`) используют и этот
загрузчик, и `BaseAppConfig`, иначе процессы расходились бы в том, что читают.

`python-dotenv` — прямая зависимость проекта (`pyproject.toml`), поэтому
загрузчик читает файлы напрямую без optional-ветки.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import dotenv_values

from src.infrastructure.config.secrets import decrypt_value, is_encrypted

if TYPE_CHECKING:
    from collections.abc import Iterable

__all__ = [
    'ENV_DIR_NAME',
    'PROFILE_ENV_VAR',
    'env_dir',
    'load_env_file',
    'load_env_files',
    'repo_root',
    'resolve_env_files',
    'resolve_env_value',
]

#: Переменная окружения с профилем запуска. Литерал объявлен здесь: профиль
#: выбирает набор dotenv-файлов, а `BaseAppConfig` переиспользует имя.
PROFILE_ENV_VAR: str = 'APP_ENV'

#: Каталог dotenv-файлов относительно корня репозитория.
ENV_DIR_NAME: str = 'environment'

#: Профиль, в котором локальный оверлей не читается.
_PRODUCTION_PROFILE: str = 'prod'

#: Корень репозитория (`src/infrastructure/config/env.py` → parents[3]).
_REPO_ROOT = Path(__file__).resolve().parents[3]

_log = logging.getLogger(__name__)

#: Уже выданные предупреждения (`код`, путь): `BaseAppConfig` резолвит файлы на
#: каждый класс, и без дедупликации одно событие печаталось бы десятки раз.
_warned: set[tuple[str, str]] = set()


def _warn_once(code: str, path: Path, message: str) -> None:
    """Выдать WARNING один раз на пару (код, путь)."""
    key = (code, str(path))
    if key in _warned:
        return
    _warned.add(key)
    _log.warning(message, extra={'code': code, 'path': str(path)})


def repo_root() -> Path:
    """Вернуть корень репозитория независимо от cwd и `APP_CONFIG_DIR`."""
    return _REPO_ROOT


def env_dir(base_dir: Path | None = None) -> Path:
    """Вернуть каталог dotenv-файлов стенда.

    Args:
        base_dir: Корень репозитория; по умолчанию фактический корень.

    Returns:
        Путь `<корень>/environment`.
    """
    return (base_dir or _REPO_ROOT) / ENV_DIR_NAME


def resolve_env_value(
    name: str,
    *,
    default: str = '',
    base_dir: Path | None = None,
    use_dotenv: bool = True,
) -> str:
    """Прочитать одну переменную с тем же приоритетом, что и конфигурация.

    Порядок источников: переменная процесса (сильнее всего) → dotenv-файлы
    стенда от `.env.local` к `.env` → `default`. Значение `enc:` расшифровывается
    независимо от источника; ошибка отсутствующего или неверного
    `APPLICATION_KEY` содержит имя переменной, чтобы было понятно, что именно
    не удалось прочитать. Нужна для редких читателей вне `BaseAppConfig`
    (DSN advisory-lock, ops-скрипты), чтобы они не теряли dotenv и шифрование.

    Args:
        name: Имя переменной окружения.
        default: Значение при отсутствии переменной в процессе и dotenv-файлах.
        base_dir: Корень репозитория для `environment/`; по умолчанию фактический.
        use_dotenv: Читать ли dotenv-файлы (`False` для классов с отключённым
            dotenv-источником — тесты и изолированные вызовы).

    Returns:
        Открытое (расшифрованное, если было `enc:`) значение либо `default`.

    Raises:
        SecretsKeyMissingError: Значение зашифровано, но `APPLICATION_KEY` не задан.
        SecretsDecryptError: Ключ не подходит к шифротексту.
    """
    raw = os.environ.get(name)
    if raw is None and use_dotenv:
        raw = _dotenv_env_value(name, base_dir=base_dir)
    if raw is None:
        return default
    stripped = raw.strip()
    if is_encrypted(stripped):
        return decrypt_value(stripped, name=name)
    return raw


def _dotenv_env_value(name: str, *, base_dir: Path | None) -> str | None:
    """Найти имя в существующих dotenv-файлах от сильного к слабому."""
    wanted = name.strip().upper()
    for path in reversed(resolve_env_files(base_dir=base_dir)):
        values = dotenv_values(path)
        for key, value in values.items():
            if key.strip().upper() == wanted and value is not None:
                return value
    return None


def resolve_env_files(profile: str | None = None, *, base_dir: Path | None = None) -> tuple[Path, ...]:
    """Собрать существующие dotenv-файлы в порядке возрастания приоритета.

    Порядок списка — от слабого к сильному (`environment/.env`,
    `environment/.env.<profile>`, `environment/.env.local`): `DotEnvSettingsSource`
    применяет файлы по порядку, и побеждает последний. `load_env_file()` читает
    тот же список в обратном порядке с `override=False`, поэтому итоговый
    победитель совпадает.

    В профиле `prod` локальный оверлей не читается: личный файл разработчика не
    должен менять production-стенд. Пока в `environment/` нет ни одного файла
    стенда, читается legacy `.env` из корня репозитория — с предупреждением о
    переезде, а не молчаливым игнорированием.

    Args:
        profile: Профиль запуска; по умолчанию `APP_ENV` процесса либо `local`.
        base_dir: Корень репозитория; по умолчанию фактический корень.

    Returns:
        Существующие файлы в порядке возрастания приоритета.
    """
    root = base_dir or _REPO_ROOT
    directory = env_dir(root)
    raw_profile = profile if profile is not None else os.getenv(PROFILE_ENV_VAR)
    name = (raw_profile or '').strip().lower() or 'local'

    candidates = [directory / '.env', directory / f'.env.{name}']
    local_overlay = directory / '.env.local'
    if name == _PRODUCTION_PROFILE:
        if local_overlay.is_file():
            _warn_once(
                'dotenv_local_ignored_in_prod',
                local_overlay,
                'локальный dotenv проигнорирован в профиле prod',
            )
    else:
        candidates.append(local_overlay)

    existing: list[Path] = []
    for path in candidates:
        # При профиле `local` профильный файл и локальный оверлей — один путь.
        if path.is_file() and path not in existing:
            existing.append(path)
    if existing:
        return tuple(existing)

    # Legacy читается, только если в `environment/` вообще нет файлов стенда:
    # наличие `.env.prod` уже означает, что раскладка переехала.
    if directory.is_dir() and any(_standalone_files(directory)):
        legacy = root / '.env'
        if legacy.is_file():
            _warn_once(
                'dotenv_legacy_root_ignored',
                legacy,
                'корневой .env проигнорирован: настройки стенда живут в environment/, выполните `make env`',
            )
        return ()

    legacy = root / '.env'
    if legacy.is_file():
        _warn_once(
            'dotenv_legacy_root',
            legacy,
            'корневой .env читается как legacy: выполните `make env`',
        )
        return (legacy,)
    return ()


def load_env_file() -> tuple[Path, ...]:
    """Прочитать dotenv-файлы стенда в `os.environ`.

    Файлы берутся из `resolve_env_files()` и применяются от сильного к слабому:
    переменные, уже заданные процессом, не перезаписываются (shell, compose и CI
    сильнее файла). `APP_ENV` из файла игнорируется — профиль выбирает набор
    файлов до их чтения, поэтому значение из `.env.local` зафиксировало бы не тот
    профиль и не тот набор оверлеев.

    Returns:
        Фактически прочитанные файлы в порядке возрастания приоритета (пустой
        кортеж, если файлов нет: тогда работают только переменные процесса).
    """
    return load_env_files(resolve_env_files())


def load_env_files(paths: Iterable[Path]) -> tuple[Path, ...]:
    """Прочитать указанные dotenv-файлы в `os.environ` без перезаписи.

    Нужен читателям с нестандартной раскладкой (явный `--env-file` в
    preflight): семантика та же, что у `load_env_file`, — процесс сильнее файла.

    Args:
        paths: Файлы в порядке возрастания приоритета.

    Returns:
        Фактически прочитанные файлы в переданном порядке.
    """
    loaded: list[Path] = []
    for path in reversed(tuple(paths)):
        if not path.is_file():
            continue
        values = dotenv_values(path)
        loaded.append(path)
        for key, value in values.items():
            if key.strip().upper() == PROFILE_ENV_VAR:
                _warn_once(
                    'app_env_in_file',
                    path,
                    'APP_ENV из dotenv-файла проигнорирован: профиль задаёт процесс',
                )
                continue
            if value is None:
                continue
            os.environ.setdefault(key, value)
            # Расшифровываем только прочитанные ключи: глобальный проход по
            # окружению задевал бы чужие секреты и падал на другом ключе.
            current = os.environ.get(key, '')
            if is_encrypted(current):
                os.environ[key] = decrypt_value(current, name=key)

    if not loaded:
        _log.debug('dotenv-файлы не найдены: используются переменные процесса')
        return ()
    _log.debug('dotenv загружен', extra={'files': [str(path) for path in reversed(loaded)]})
    return tuple(reversed(loaded))


def _standalone_files(directory: Path) -> list[str]:
    """Имена файлов стенда в каталоге (шаблоны `*.sample` не считаются)."""
    return [
        entry.name
        for entry in directory.iterdir()
        if entry.is_file() and entry.name.startswith('.env') and not entry.name.endswith('.sample')
    ]
