"""Read-only preflight HA/PITR перед production.

Проверяет то, что должно быть верно до релиза и не требует production-трафика:
env-инварианты, пререквизиты `pg_settings`, репликацию/архив/бэкап через
`durability_probe`. Не заменяет restore drill и не доказывает PITR.

    APP_ENV=prod PREFLIGHT_DATABASE_URL=postgresql://... \
        uv run python scripts/ops/production_preflight.py

Коды выхода: 0 — ready, 1 — blocked, 2 — ошибка конфигурации/БД.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse

import psycopg
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import scripts._bootstrap  # noqa: F401 - проверка корня до импорта src.*
from scripts._errors import sanitize_error
from scripts.ops.durability_probe import Limits, build_report, collect_snapshot
from src.agent_core.agent_tracing.ca import resolve_ca_certificate
from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.agent_core.persistence.settings import PersistenceConfig
from src.infrastructure.config.app_config import Environment, parse_env_bool
from src.infrastructure.config.env import env_dir, load_env_files, resolve_env_files, resolve_env_value
from src.infrastructure.config.observability import (
    LOCAL_HOSTS,
    PHOENIX_CA_CERTIFICATE_ENV,
    ObservabilityConfig,
)
from src.infrastructure.config.registration import (
    REGISTRATION_ALLOW_PUBLIC_ENV,
    REGISTRATION_ENABLED_ENV,
)
from src.infrastructure.config.runtime_env import DEFAULT_BOOTSTRAP_ROLE
from src.infrastructure.config.secrets import SecretStorageError
from src.infrastructure.config.storage import StorageConfig
from src.infrastructure.observability import available_backends, neutral_env_present

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

_DSN_ENV = 'PREFLIGHT_DATABASE_URL'
_SETTINGS = (
    'wal_level',
    'archive_mode',
    'archive_command',
    'synchronous_standby_names',
    'max_wal_senders',
    'ssl',
)

#: Минимальная длина ключа подписи сессий Reflex в байтах (docs/arch/deployment.md).
_MIN_REFLEX_SECRET_BYTES = 32

#: Известные заглушки/дефолты секретов из compose/sample-файлов. Значения
#: сравниваются в нижнем регистре и никогда не выводятся в отчёт.
_PLACEHOLDER_SECRETS = frozenset(
    {
        '<32+ bytes hex from secrets.token_hex(32)>',
        'prodlike-stand-only-not-a-secret-0123456789abcdef',
        'change-me',
        'changeme',
        'replace-me',
        'secret',
        'secret-key',
        'dev-secret',
        'not-a-secret',
    }
)

#: Дефолтные креды S3-совместимого хранилища из compose/sample-файлов.
_PLACEHOLDER_S3_CREDENTIALS = frozenset({'sisyphus', 'sisyphus_storage_pass', 'minioadmin', 'minioadmin123'})


def _flag(env: Mapping[str, str], name: str, *, default: bool = False) -> bool:
    """Прочитать булев env-флаг по общему правилу pydantic-конфигурации."""
    return parse_env_bool(env.get(name, ''), default=default, strict=False, name=name)


def _strict_flag(env: Mapping[str, str], name: str, *, default: bool = False) -> tuple[bool, str | None]:
    """Разобрать флаг строго; вернуть `(значение, причина_ошибки)`."""
    try:
        return parse_env_bool(env.get(name, ''), default=default, name=name), None
    except ValueError as exc:
        return default, str(exc)


def _format_validation_error(exc: ValidationError) -> str:
    """Кратко перечислить поля/причины без значений секретов."""
    parts: list[str] = []
    for error in exc.errors(include_url=False):
        location = '.'.join(str(part) for part in error.get('loc', ()))
        message = str(error.get('msg', ''))
        parts.append(f'{location}: {message}' if location else message)
    return '; '.join(parts) or 'ошибка валидации'


def _config_validation_status(
    cls: type[PersistenceConfig] | type[StorageConfig],
    env: Mapping[str, str],
) -> tuple[bool, str]:
    """Провалидировать production-конфиг через его же pydantic-инварианты."""
    try:
        cls.from_env_mapping(env, app_env=Environment.PROD)
    except ValidationError as exc:
        return False, _format_validation_error(exc)
    except SecretStorageError as exc:
        return False, str(exc)
    return True, f'{cls.__name__}: production-инварианты выполнены'


def _is_placeholder(value: str) -> bool:
    """Значение похоже на дефолт/заглушку из конфигурации стенда."""
    normalized = value.strip().casefold()
    if not normalized:
        return True
    if normalized in _PLACEHOLDER_SECRETS:
        return True
    return normalized.startswith('<') and normalized.endswith('>')


def _s3_credential_is_placeholder(value: str) -> bool:
    """Кредо S3 пустое или совпадает с известным дефолтом compose/sample."""
    normalized = value.strip().casefold()
    return not normalized or normalized in _PLACEHOLDER_S3_CREDENTIALS


def _is_ui_service(service_name: str) -> bool:
    """UI-процесс помечается суффиксом `-ui`; его трейсинг fail-open."""
    return service_name.strip().lower().endswith('-ui')


def _evaluate_phoenix(env: Mapping[str, str], add: Callable[[str, str, str], None]) -> None:
    """Провалидировать `PhoenixTracingConfig` и production-политику Phoenix.

    Конфиг собирается тем же `from_env_mapping(..., app_env=PROD)`, что и
    остальные production-настройки: опечатки и небезопасные значения дают
    понятную причину блокировки. `PHOENIX_REQUIRED` в production-раскладке
    обязателен для worker'ов (`true`); UI (`sisyphus-ui`) работает с `false`
    и стартует без коллектора. Пустой/отсутствующий required в preflight
    трактуется как `true` — как и раньше для production-стенда.
    """
    normalized = {str(key).strip().upper(): value for key, value in env.items()}
    if not str(normalized.get('PHOENIX_REQUIRED', '')).strip():
        normalized['PHOENIX_REQUIRED'] = 'true'
    try:
        config = PhoenixTracingConfig.from_env_mapping(normalized, app_env=Environment.PROD)
    except ValidationError as exc:
        add('phoenix_config', 'blocked', _format_validation_error(exc))
        return
    except (SecretStorageError, ValueError) as exc:
        add('phoenix_config', 'blocked', str(exc))
        return
    add('phoenix_config', 'ok', 'PhoenixTracingConfig: production-инварианты выполнены')
    if not config.enabled or 'PHOENIX_ENABLED' not in normalized:
        return

    api_key = config.api_key.get_secret_value() if config.api_key is not None else ''
    add(
        'phoenix_key',
        'ok' if api_key.strip() else 'blocked',
        'PHOENIX_ENABLED требует PHOENIX_API_KEY',
    )
    ca = resolve_ca_certificate(config.ca_certificate, env=normalized)
    if ca.error is not None:
        add('phoenix_ca', 'blocked', ca.detail or f'CA-сертификат Phoenix: {ca.error}')
    else:
        add('phoenix_ca', 'ok' if ca.path else 'blocked', 'нужен CA-сертификат Phoenix')
    ui_service = _is_ui_service(config.service_name)
    if config.required:
        add('phoenix_required', 'ok', 'в production worker требует PHOENIX_REQUIRED=true')
    elif ui_service:
        add(
            'phoenix_required',
            'ok',
            f'UI-процесс ({config.service_name}) работает с PHOENIX_REQUIRED=false: трейсинг fail-open',
        )
    else:
        add(
            'phoenix_required',
            'blocked',
            'в production worker обязан иметь PHOENIX_REQUIRED=true; false допустим только для UI',
        )


def _is_local_endpoint(url: str) -> bool:
    """Вернуть `True`, если хост URL входит в локальный allowlist."""
    host = (urlparse(url).hostname or '').lower()
    return host in LOCAL_HOSTS


def _secret_text(secret: object | None) -> str:
    """Вернуть непустое значение `SecretStr`/строки без раскрытия в отчёт."""
    if secret is None:
        return ''
    getter = getattr(secret, 'get_secret_value', None)
    raw = getter() if callable(getter) else str(secret)
    return str(raw).strip()


def _evaluate_required(
    check_prefix: str, service_name: str, required: bool, add: Callable[[str, str, str], None]
) -> None:
    """Проверить production-политику `required` так же, как для Phoenix."""
    env_name = 'PHOENIX_REQUIRED' if check_prefix == 'phoenix' else 'OBSERVABILITY_REQUIRED'
    ui_service = _is_ui_service(service_name)
    if required:
        add(f'{check_prefix}_required', 'ok', f'в production worker требует {env_name}=true')
    elif ui_service:
        add(
            f'{check_prefix}_required',
            'ok',
            f'UI-процесс ({service_name}) работает с {env_name}=false: трейсинг fail-open',
        )
    else:
        add(
            f'{check_prefix}_required',
            'blocked',
            f'в production worker обязан иметь {env_name}=true; false допустим только для UI',
        )


def _evaluate_ca(
    name: str,
    configured: str | None,
    normalized: Mapping[str, str],
    add: Callable[[str, str, str], None],
    *,
    required: bool,
    label: str,
) -> None:
    """Проверить CA-сертификат backend'а; для новых backend'ов он необязателен."""
    env = normalized
    if name != 'phoenix_ca':
        env = {key: value for key, value in normalized.items() if key != PHOENIX_CA_CERTIFICATE_ENV}
    resolution = resolve_ca_certificate(configured, env=env)
    if resolution.error is not None:
        add(name, 'blocked', resolution.detail or f'CA-сертификат {label}: {resolution.error}')
        return
    if resolution.path:
        add(name, 'ok', f'CA-сертификат {label} проверен')
    elif required:
        add(name, 'blocked', f'нужен CA-сертификат {label}')
    else:
        add(name, 'ok', f'CA-сертификат {label} не задан — системные корни')


def _evaluate_phoenix_section(
    config: ObservabilityConfig,
    normalized: Mapping[str, str],
    add: Callable[[str, str, str], None],
) -> None:
    """Проверить нейтральную Phoenix-секцию: ключ, CA и required."""
    section = config.phoenix
    add(
        'phoenix_key',
        'ok' if _secret_text(section.api_key) else 'blocked',
        'Phoenix требует OBSERVABILITY_PHOENIX__API_KEY',
    )
    _evaluate_ca('phoenix_ca', section.ca_certificate, normalized, add, required=True, label='Phoenix')
    _evaluate_required('phoenix', config.service_name, config.required, add)


def _evaluate_langfuse(
    config: ObservabilityConfig,
    normalized: Mapping[str, str],
    add: Callable[[str, str, str], None],
) -> None:
    """Проверить секцию Langfuse: проект, секрет, CA и required."""
    section = config.langfuse
    add(
        'langfuse_project',
        'ok' if section.effective_project_id else 'blocked',
        'нужен OBSERVABILITY_LANGFUSE__PROJECT_ID или PUBLIC_KEY',
    )
    add(
        'langfuse_secret_key',
        'ok' if _secret_text(section.secret_key) else 'blocked',
        'нужен OBSERVABILITY_LANGFUSE__SECRET_KEY',
    )
    _evaluate_ca('langfuse_ca', section.ca_certificate, normalized, add, required=False, label='Langfuse')
    _evaluate_required('langfuse', config.service_name, config.required, add)


def _evaluate_mlflow(
    config: ObservabilityConfig,
    normalized: Mapping[str, str],
    add: Callable[[str, str, str], None],
) -> None:
    """Проверить секцию MLflow: эксперимент, ключ внешнего endpoint и CA."""
    section = config.mlflow
    add(
        'mlflow_experiment_id',
        'ok' if section.experiment_id.strip() else 'blocked',
        'нужен OBSERVABILITY_MLFLOW__EXPERIMENT_ID',
    )
    if _is_local_endpoint(section.base_url):
        add('mlflow_api_key', 'ok', 'локальный MLflow не требует ключа')
    else:
        add(
            'mlflow_api_key',
            'ok' if _secret_text(section.api_key) else 'blocked',
            'для внешнего MLflow нужен OBSERVABILITY_MLFLOW__API_KEY',
        )
    _evaluate_ca('mlflow_ca', section.ca_certificate, normalized, add, required=False, label='MLflow')
    _evaluate_required('mlflow', config.service_name, config.required, add)


def _evaluate_opik(
    config: ObservabilityConfig,
    normalized: Mapping[str, str],
    add: Callable[[str, str, str], None],
) -> None:
    """Проверить секцию Opik: ключ, проект, workspace и CA."""
    section = config.opik
    add(
        'opik_api_key',
        'ok' if _secret_text(section.api_key) else 'blocked',
        'нужен OBSERVABILITY_OPIK__API_KEY',
    )
    add(
        'opik_project',
        'ok' if section.project_name.strip() else 'blocked',
        'нужен OBSERVABILITY_OPIK__PROJECT_NAME',
    )
    add(
        'opik_workspace',
        'ok' if section.workspace.strip() else 'blocked',
        'нужен OBSERVABILITY_OPIK__WORKSPACE',
    )
    _evaluate_ca('opik_ca', section.ca_certificate, normalized, add, required=False, label='Opik')
    _evaluate_required('opik', config.service_name, config.required, add)


def _evaluate_neutral_observability(
    normalized: Mapping[str, str],
    add: Callable[[str, str, str], None],
) -> None:
    """Проверить выбранный backend `ObservabilityConfig` в production."""
    backend = str(normalized.get('OBSERVABILITY_BACKEND', '')).strip().lower() or 'phoenix'
    allowed = available_backends()
    if backend not in allowed:
        add(
            'observability_backend',
            'blocked',
            f'неизвестный backend наблюдаемости {backend!r}; доступно: {", ".join(allowed)}',
        )
        return
    effective = dict(normalized)
    if not str(effective.get('OBSERVABILITY_REQUIRED', '')).strip():
        effective['OBSERVABILITY_REQUIRED'] = 'true'
    try:
        config = ObservabilityConfig.from_env_mapping(effective, app_env=Environment.PROD)
    except ValidationError as exc:
        add(f'{backend}_config', 'blocked', _format_validation_error(exc))
        return
    except (SecretStorageError, ValueError) as exc:
        add(f'{backend}_config', 'blocked', str(exc))
        return
    add(
        f'{backend}_config',
        'ok',
        f'ObservabilityConfig: production-инварианты выполнены (backend={config.backend})',
    )
    if not config.enabled:
        return
    if backend == 'phoenix':
        _evaluate_phoenix_section(config, effective, add)
    elif backend == 'langfuse':
        _evaluate_langfuse(config, effective, add)
    elif backend == 'mlflow':
        _evaluate_mlflow(config, effective, add)
    else:
        _evaluate_opik(config, effective, add)


def _evaluate_observability(env: Mapping[str, str], add: Callable[[str, str, str], None]) -> None:
    """Проверить observability: legacy Phoenix-only или выбранный neutral backend."""
    normalized = {str(key).strip().upper(): value for key, value in env.items()}
    if not neutral_env_present(normalized):
        _evaluate_phoenix(normalized, add)
        return
    _evaluate_neutral_observability(normalized, add)


def evaluate_env(env: Mapping[str, str]) -> list[dict[str, object]]:
    """Проверить env-инварианты production-контура."""
    checks: list[dict[str, object]] = []

    def add(name: str, status: str, reason: str) -> None:
        checks.append({'check': name, 'status': status, 'reason': reason})

    add(
        'app_env',
        'ok' if env.get('APP_ENV', '').strip() == 'prod' else 'blocked',
        'APP_ENV должен быть prod',
    )
    lock_dsn = env.get('SISYPHUS_WORKER_LOCK_DSN', '').strip()
    add(
        'worker_lock_dsn',
        'ok' if lock_dsn and 'pgbouncer' not in lock_dsn.lower() else 'blocked',
        'нужен прямой DSN для session advisory lock, не PgBouncer',
    )
    bootstrap_username = env.get('SISYPHUS_BOOTSTRAP_USERNAME', '').strip()
    # Пароль не strip'аем: рантайм считает заданным любое непустое значение.
    bootstrap_password = env.get('SISYPHUS_BOOTSTRAP_PASSWORD', '')
    bootstrap_set = bool(bootstrap_username or bootstrap_password)
    add(
        'bootstrap_credentials',
        'blocked' if bootstrap_set else 'ok',
        'bootstrap-креды не задаются в production: пользователь создаётся `create_user`',
    )
    # Роль по умолчанию совпадает с рантаймом (`DEFAULT_BOOTSTRAP_ROLE`), поэтому её
    # отсутствие при заданных кредах тоже означает администратора.
    bootstrap_role = env.get('SISYPHUS_BOOTSTRAP_ROLE', '').strip() or DEFAULT_BOOTSTRAP_ROLE
    allow_admin, allow_admin_error = _strict_flag(env, 'SISYPHUS_BOOTSTRAP_ALLOW_ADMIN')
    add(
        'bootstrap_admin_role',
        'blocked' if bootstrap_set and bootstrap_role == 'admin' and not allow_admin else 'ok',
        allow_admin_error or 'bootstrap-роль admin требует SISYPHUS_BOOTSTRAP_ALLOW_ADMIN=1',
    )
    session_secure, session_secure_error = _strict_flag(env, 'SISYPHUS_SESSION_COOKIE_SECURE')
    add(
        'session_cookie_secure',
        'ok' if session_secure else 'blocked',
        session_secure_error
        or 'cookie в production только Secure: задайте SISYPHUS_SESSION_COOKIE_SECURE=1 (0 — plain-HTTP стенд)',
    )
    reflex_secret = env.get('REFLEX_SECRET_KEY', '').strip()
    reflex_secret_ok = (
        not _is_placeholder(reflex_secret) and len(reflex_secret.encode('utf-8')) >= _MIN_REFLEX_SECRET_BYTES
    )
    add(
        'reflex_secret_key',
        'ok' if reflex_secret_ok else 'blocked',
        f'нужен случайный REFLEX_SECRET_KEY ≥{_MIN_REFLEX_SECRET_BYTES} байт без дефолтных заглушек',
    )
    application_key = env.get('APPLICATION_KEY', '').strip()
    add(
        'application_key',
        'ok' if not _is_placeholder(application_key) else 'blocked',
        'APPLICATION_KEY обязателен в production и не может быть пустой заглушкой',
    )
    # App и compose читают STORAGE_S3__*; legacy SISYPHUS_S3__* оставлен для
    # старых стендов и проверяется тоже — значения в отчёт не попадают.
    s3_access = env.get('STORAGE_S3__ACCESS_KEY', '') or env.get('SISYPHUS_S3_ACCESS_KEY', '')
    s3_secret = env.get('STORAGE_S3__SECRET_KEY', '') or env.get('SISYPHUS_S3_SECRET_KEY', '')
    explicit_s3 = (
        env.get('STORAGE_S3__ACCESS_KEY', ''),
        env.get('STORAGE_S3__SECRET_KEY', ''),
        env.get('SISYPHUS_S3_ACCESS_KEY', ''),
        env.get('SISYPHUS_S3_SECRET_KEY', ''),
    )
    s3_ok = (
        not _s3_credential_is_placeholder(s3_access)
        and not _s3_credential_is_placeholder(s3_secret)
        and not any(value and _s3_credential_is_placeholder(value) for value in explicit_s3)
    )
    add(
        's3_credentials',
        'ok' if s3_ok else 'blocked',
        'нужны непустые STORAGE_S3__/SISYPHUS_S3 креды без дефолтных значений стенда',
    )
    # Публичная регистрация в prod — два независимых флага: включение и явное
    # разрешение публичности. Один `ENABLED=1` означает половинчатую настройку.
    add(
        'registration_public',
        'blocked' if _flag(env, REGISTRATION_ENABLED_ENV) and not _flag(env, REGISTRATION_ALLOW_PUBLIC_ENV) else 'ok',
        f'регистрация в prod требует {REGISTRATION_ENABLED_ENV}=1 и {REGISTRATION_ALLOW_PUBLIC_ENV}=1',
    )
    _evaluate_observability(env, add)
    if env.get('APP_ENV', '').strip().lower() == 'prod':
        for check_name, config_cls in (
            ('persistence_config', PersistenceConfig),
            ('storage_config', StorageConfig),
        ):
            valid, detail = _config_validation_status(config_cls, env)
            add(check_name, 'ok' if valid else 'blocked', detail)
    return checks


def env_file_paths(auto_paths: Sequence[Path], explicit_env_file: Path | None) -> tuple[Path, ...]:
    """Собрать пути dotenv в порядке возрастания приоритета для `load_env_files`.

    Явный `--env-file` сильнее автоматических файлов стенда, но слабее уже
    заданных переменных процесса (`load_env_files` не перезаписывает `os.environ`).
    """
    if explicit_env_file is None:
        return tuple(auto_paths)
    return (*auto_paths, explicit_env_file)


def evaluate_layout(env: Mapping[str, str], *, explicit_env_file: Path | None) -> list[dict[str, object]]:
    """Проверить раскладку dotenv: production-переменные живут в `environment/`.

    Preflight проверяет то окружение, с которым стартует приложение. Файлы
    стенда переехали в `environment/`, поэтому голый shell с десятком `export`
    больше не считается нормой: в prod нужен `environment/.env.prod` либо явный
    `--env-file`, иначе ревью не увидит полный набор значений.
    """
    if env.get('APP_ENV', '').strip().lower() != 'prod':
        return [{'check': 'env_layout', 'status': 'ok', 'reason': 'не production: файл раскладки не требуется'}]
    if explicit_env_file is not None:
        return [{'check': 'env_layout', 'status': 'ok', 'reason': f'явный env-файл: {explicit_env_file}'}]
    prod_env = env_dir() / '.env.prod'
    if prod_env.is_file():
        return [{'check': 'env_layout', 'status': 'ok', 'reason': f'production-переменные в {prod_env}'}]
    return [
        {
            'check': 'env_layout',
            'status': 'blocked',
            'reason': f'production-переменные должны жить в {prod_env} либо в явном --env-file',
        }
    ]


def evaluate_settings(settings: Mapping[str, object], *, in_recovery: bool) -> list[dict[str, object]]:
    """Проверить pg_settings, обязательные для HA/PITR."""
    checks: list[dict[str, object]] = []

    def add(name: str, status: str, reason: str, value: object = None) -> None:
        checks.append({'check': name, 'status': status, 'reason': reason, 'value': value})

    add(
        'primary_role',
        'blocked' if in_recovery else 'ok',
        'preflight запускается на primary, не на standby',
        in_recovery,
    )
    wal_level = str(settings.get('wal_level') or '')
    add('wal_level', 'ok' if wal_level in {'replica', 'logical'} else 'blocked', 'нужен wal_level=replica', wal_level)
    archive_mode = str(settings.get('archive_mode') or 'off')
    add(
        'archive_mode',
        'ok' if archive_mode in {'on', 'always'} else 'blocked',
        'нужен archive_mode=on|always',
        archive_mode,
    )
    archive_command = str(settings.get('archive_command') or '').strip()
    add('archive_command', 'ok' if archive_command else 'blocked', 'нужна команда WAL-архива', bool(archive_command))
    wal_senders = int(str(settings.get('max_wal_senders') or 0))
    add('max_wal_senders', 'ok' if wal_senders >= 1 else 'blocked', 'нужен минимум один WAL sender', wal_senders)
    sync = str(settings.get('synchronous_standby_names') or '').strip()
    add('synchronous_standby_names', 'ok' if sync else 'blocked', 'нужен синхронный standby для HA', sync)
    ssl = str(settings.get('ssl') or 'off')
    add('ssl', 'ok' if ssl == 'on' else 'warning', 'TLS желателен для production', ssl)
    return checks


def evaluate_replication(replication: Mapping[str, object] | None) -> list[dict[str, object]]:
    """Требовать streaming-реплику с известным лагом, а не просто строку в pg_stat_replication."""
    if replication is None:
        return [
            {
                'check': 'replication_streaming',
                'status': 'blocked',
                'reason': 'pg_stat_replication пуст',
                'value': None,
            }
        ]
    streaming = int(str(replication.get('streaming') or 0))
    lag = replication.get('max_lag_seconds')
    return [
        {
            'check': 'replication_streaming',
            'status': 'ok' if streaming >= 1 else 'blocked',
            'reason': 'нужна хотя бы одна streaming-реплика',
            'value': streaming,
        },
        {
            'check': 'replication_lag_known',
            'status': 'ok' if lag is not None else 'blocked',
            'reason': 'лаг реплики должен быть измерен',
            'value': lag,
        },
    ]


def _collect_settings(dsn: str) -> tuple[dict[str, object], bool]:
    """Прочитать pg_settings и pg_is_in_recovery в read-only транзакции."""
    conn = psycopg.connect(dsn)
    try:
        conn.read_only = True
        with conn.cursor() as cur:
            cur.execute('SELECT name, setting FROM pg_settings WHERE name = ANY(%s)', (list(_SETTINGS),))
            settings: dict[str, object] = {str(row[0]): row[1] for row in cur.fetchall()}
            cur.execute('SELECT pg_is_in_recovery()')
            row = cur.fetchone()
            in_recovery = bool(row[0]) if row is not None else False
    finally:
        conn.close()
    return settings, in_recovery


def _status(checks: Sequence[Mapping[str, object]], violations: Sequence[object]) -> str:
    """ready только без blocked/violations; warning не блокирует."""
    if any(item.get('status') == 'blocked' for item in checks) or violations:
        return 'blocked'
    return 'ready' if not any(item.get('status') == 'warning' for item in checks) else 'ready_with_warnings'


def main(argv: Sequence[str] | None = None) -> int:
    """Собрать preflight-отчёт."""
    parser = argparse.ArgumentParser(description='HA/PITR preflight (read-only)')
    parser.add_argument('--backup-dir', type=Path, default=None)
    parser.add_argument(
        '--env-file',
        type=Path,
        default=None,
        help='Явный dotenv-файл стенда; по умолчанию environment/.env.local, .env.<APP_ENV>, .env.',
    )
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)

    # Preflight читает те же dotenv-файлы, что приложение: иначе APP_ENV=prod
    # без export'ов даст ложный blocked. Явный файл сильнее auto, процесс — сильнее обоих.
    load_env_files(env_file_paths(resolve_env_files(), args.env_file))

    try:
        dsn = resolve_env_value(_DSN_ENV).strip() or resolve_env_value('DATABASE_URL').strip()
    except SecretStorageError as exc:
        print(f'production_preflight: {sanitize_error(exc, "")}', file=sys.stderr)
        return 2
    if not dsn:
        print(f'production_preflight: задайте {_DSN_ENV} или DATABASE_URL', file=sys.stderr)
        return 2
    backup_dir = args.backup_dir or Path(os.getenv('BACKUP_DIR', 'backups'))
    try:
        settings, in_recovery = _collect_settings(dsn)
        snapshot = collect_snapshot(dsn, backup_dir=backup_dir)
        report = build_report(
            snapshot,
            Limits(require_replica=True),
            generated_at=datetime.now(tz=UTC),
        )
    except Exception as exc:  # noqa: BLE001 - CLI без секретов
        print(f'production_preflight: {type(exc).__name__}: {sanitize_error(exc, dsn)}', file=sys.stderr)
        return 2
    checks = [
        *evaluate_env(os.environ),
        *evaluate_layout(os.environ, explicit_env_file=args.env_file),
        *evaluate_settings(settings, in_recovery=in_recovery),
        *evaluate_replication(snapshot.replication),
    ]
    status = _status(checks, report['violations'])
    output = {
        'status': status,
        'checks': checks,
        'durability': report,
        'generated_at': datetime.now(tz=UTC).isoformat(),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2, default=str))
    if not args.json:
        print(f'production_preflight: {status}', file=sys.stderr)
    return 0 if status.startswith('ready') else 1


if __name__ == '__main__':
    raise SystemExit(main())
