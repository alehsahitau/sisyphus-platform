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

import psycopg

ROOT = Path(__file__).resolve().parents[2]
if not (ROOT / 'pyproject.toml').is_file():
    raise SystemExit(f'не найден корень репозитория: {ROOT}')
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts._errors import sanitize_error  # noqa: E402
from scripts.ops.durability_probe import Limits, build_report, collect_snapshot  # noqa: E402
from src.infrastructure.config.env import env_dir, load_env_file, load_env_files  # noqa: E402
from src.infrastructure.config.registration import (  # noqa: E402
    REGISTRATION_ALLOW_PUBLIC_ENV,
    REGISTRATION_ENABLED_ENV,
)

if TYPE_CHECKING:
    from collections.abc import Mapping, Sequence

_DSN_ENV = 'PREFLIGHT_DATABASE_URL'
_SETTINGS = (
    'wal_level',
    'archive_mode',
    'archive_command',
    'synchronous_standby_names',
    'max_wal_senders',
    'ssl',
)
_TRUTHY = frozenset({'1', 'true', 'yes', 'on'})
_FALSY = frozenset({'0', 'false', 'no', 'off'})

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


def _flag(env: Mapping[str, str], name: str) -> bool:
    """Прочитать булев env-флаг (`1/true/yes/on`)."""
    return env.get(name, '').strip().lower() in _TRUTHY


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
    # Роль по умолчанию совпадает с рантаймом (`admin`), поэтому её отсутствие
    # при заданных кредах тоже означает администратора.
    bootstrap_role = env.get('SISYPHUS_BOOTSTRAP_ROLE', '').strip() or 'admin'
    add(
        'bootstrap_admin_role',
        'blocked'
        if bootstrap_set and bootstrap_role == 'admin' and not _flag(env, 'SISYPHUS_BOOTSTRAP_ALLOW_ADMIN')
        else 'ok',
        'bootstrap-роль admin требует SISYPHUS_BOOTSTRAP_ALLOW_ADMIN=1',
    )
    add(
        'session_cookie_secure',
        'ok' if _flag(env, 'SISYPHUS_SESSION_COOKIE_SECURE') else 'blocked',
        'cookie в production только Secure: задайте SISYPHUS_SESSION_COOKIE_SECURE=1 (0 — plain-HTTP стенд)',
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
    # App читает STORAGE_S3__*, compose — SISYPHUS_S3__*; проверяем оба
    # фактических имени, не раскрывая значения в отчёте.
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
    if _flag(env, 'PHOENIX_ENABLED'):
        add(
            'phoenix_key',
            'ok' if env.get('PHOENIX_API_KEY', '').strip() else 'blocked',
            'PHOENIX_ENABLED требует PHOENIX_API_KEY',
        )
        cert = env.get('PHOENIX_CA_CERTIFICATE', '').strip() or env.get('OTEL_EXPORTER_OTLP_CERTIFICATE', '').strip()
        add('phoenix_ca', 'ok' if cert else 'blocked', 'нужен CA-сертификат Phoenix')
        add(
            'phoenix_required',
            'blocked' if env.get('PHOENIX_REQUIRED', '').strip().lower() in _FALSY else 'ok',
            'в production коллектор обязателен: PHOENIX_REQUIRED=false отключает ветку отказа',
        )
    return checks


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
            settings = {str(row[0]): row[1] for row in cur.fetchall()}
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

    # Preflight обязан видеть то же окружение, что и приложение: dotenv-файлы
    # стенда читаются до проверок, иначе `APP_ENV=prod` без export'ов даёт
    # ложный `blocked` по отсутствующим значениям.
    load_env_file()
    if args.env_file is not None:
        load_env_files([args.env_file])

    dsn = os.getenv(_DSN_ENV, '').strip() or os.getenv('DATABASE_URL', '').strip()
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
