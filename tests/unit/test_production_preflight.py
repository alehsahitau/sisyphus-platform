"""Preflight HA/PITR: чистые проверки env и pg_settings."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from scripts._errors import sanitize_error
from scripts.ops import production_preflight
from scripts.ops.production_preflight import evaluate_env, evaluate_replication, evaluate_settings

from src.infrastructure.config.env import load_env_files

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path


@pytest.fixture(autouse=True)
def _restore_process_env() -> Iterator[None]:
    """Dotenv-загрузчик пишет в `os.environ`: вернуть окружение после теста."""
    snapshot = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(snapshot)


def _valid_env() -> dict[str, str]:
    return {
        'APP_ENV': 'prod',
        'SISYPHUS_WORKER_LOCK_DSN': 'postgresql://lock@db:5432/app',
        'SISYPHUS_SESSION_COOKIE_SECURE': '1',
        'REFLEX_SECRET_KEY': '0123456789abcdef' * 4,
        'APPLICATION_KEY': 'prod-master-passphrase',
        'PERSISTENCE_AUTO_SETUP': 'false',
        'STORAGE_BACKEND': 's3',
        'STORAGE_ALLOW_DB_FALLBACK': 'false',
        'STORAGE_S3__ENDPOINT_URL': 'http://s3:8333',
        'STORAGE_S3__BUCKET': 'sisyphus-files',
        'STORAGE_S3__ACCESS_KEY': 'prod-s3-access',
        'STORAGE_S3__SECRET_KEY': 'prod-s3-secret',
        'SISYPHUS_S3_ACCESS_KEY': 'prod-s3-access',
        'SISYPHUS_S3_SECRET_KEY': 'prod-s3-secret',
    }


def _valid_settings() -> dict[str, object]:
    return {
        'wal_level': 'replica',
        'archive_mode': 'on',
        'archive_command': 'pgbackrest archive-push %p',
        'synchronous_standby_names': 'standby1',
        'max_wal_senders': '10',
        'ssl': 'on',
    }


def test_non_prod_is_blocked() -> None:
    """На dev/test preflight не может быть ready."""
    checks = evaluate_env({'APP_ENV': 'local'})

    assert any(item['check'] == 'app_env' and item['status'] == 'blocked' for item in checks)


def test_phoenix_requires_key_and_ca() -> None:
    """Включённый Phoenix без ключа/CA блокирует релиз."""
    checks = evaluate_env({**_valid_env(), 'PHOENIX_ENABLED': 'true'})

    blocked = {item['check'] for item in checks if item['status'] == 'blocked'}
    assert {'phoenix_key', 'phoenix_ca'} <= blocked


def test_ha_settings_pass_with_sync_standby() -> None:
    """Полный HA/PITR-набор не содержит blocked."""
    checks = evaluate_settings(_valid_settings(), in_recovery=False)

    assert all(item['status'] != 'blocked' for item in checks)


def test_missing_archive_and_standby_are_blocked() -> None:
    """Нет WAL-архива или синхронного standby — релиз заблокирован."""
    settings = _valid_settings()
    settings['archive_mode'] = 'off'
    settings['synchronous_standby_names'] = ''
    checks = evaluate_settings(settings, in_recovery=False)

    blocked = {item['check'] for item in checks if item['status'] == 'blocked'}
    assert {'archive_mode', 'synchronous_standby_names'} <= blocked


def test_standby_and_insecure_tls_are_reported() -> None:
    """На standby запускать нельзя, TLS без ssl — предупреждение."""
    checks = evaluate_settings({**_valid_settings(), 'ssl': 'off'}, in_recovery=True)

    statuses = {item['check']: item['status'] for item in checks}
    assert statuses['primary_role'] == 'blocked'
    assert statuses['ssl'] == 'warning'


def test_replication_requires_streaming_and_known_lag() -> None:
    """Строка в pg_stat_replication без streaming/лага не даёт ready."""
    checks = evaluate_replication({'replicas': 1, 'streaming': 0, 'max_lag_seconds': None})

    statuses = {item['check']: item['status'] for item in checks}
    assert statuses['replication_streaming'] == 'blocked'
    assert statuses['replication_lag_known'] == 'blocked'


def test_missing_replication_is_blocked() -> None:
    """Пустой pg_stat_replication блокирует preflight."""
    checks = evaluate_replication(None)

    assert checks[0]['status'] == 'blocked'


def test_archive_mode_always_is_accepted() -> None:
    """archive_mode=always — валидный production-режим."""
    checks = evaluate_settings({**_valid_settings(), 'archive_mode': 'always'}, in_recovery=False)

    assert all(item['status'] != 'blocked' for item in checks)


def test_valid_env_passes_security_controls() -> None:
    """Production-набор без bootstrap-кредов и с Secure-cookie не блокируется."""
    checks = evaluate_env(_valid_env())

    assert all(item['status'] != 'blocked' for item in checks)


def test_bootstrap_credentials_are_blocked_in_prod() -> None:
    """Env-bootstrap в production — постоянный пароль в окружении, а не CLI."""
    checks = evaluate_env({**_valid_env(), 'SISYPHUS_BOOTSTRAP_USERNAME': 'admin'})

    statuses = {item['check']: item['status'] for item in checks}
    assert statuses['bootstrap_credentials'] == 'blocked'


def test_bootstrap_admin_role_is_blocked_without_allow_flag() -> None:
    """Роль admin (включая дефолт) требует явного allow-флага."""
    env = {
        **_valid_env(),
        'SISYPHUS_BOOTSTRAP_USERNAME': 'admin',
        'SISYPHUS_BOOTSTRAP_PASSWORD': 'secret',
    }

    with_default = {item['check']: item['status'] for item in evaluate_env(env)}
    assert with_default['bootstrap_admin_role'] == 'blocked'

    allowed = {item['check']: item['status'] for item in evaluate_env({**env, 'SISYPHUS_BOOTSTRAP_ALLOW_ADMIN': '1'})}
    assert allowed['bootstrap_admin_role'] == 'ok'


def test_session_cookie_must_be_explicitly_secure() -> None:
    """Отсутствующий или нулевой переключатель блокирует production-релиз."""
    for value in (None, '0', 'false'):
        env = {'APP_ENV': 'prod', 'SISYPHUS_WORKER_LOCK_DSN': 'postgresql://lock@db:5432/app'}
        if value is not None:
            env['SISYPHUS_SESSION_COOKIE_SECURE'] = value
        statuses = {item['check']: item['status'] for item in evaluate_env(env)}
        assert statuses['session_cookie_secure'] == 'blocked'


def test_phoenix_cannot_be_optional_in_prod() -> None:
    """Явный required=false при включённом Phoenix отключает ветку отказа worker'а."""
    env = {
        **_valid_env(),
        'PHOENIX_ENABLED': 'true',
        'PHOENIX_API_KEY': 'key',
        'PHOENIX_CA_CERTIFICATE': '/certs/server.crt',
        'PHOENIX_REQUIRED': 'false',
    }

    statuses = {item['check']: item['status'] for item in evaluate_env(env)}
    assert statuses['phoenix_required'] == 'blocked'


def test_phoenix_ui_service_can_be_optional_in_prod(tmp_path: Path) -> None:
    """UI-процесс (`sisyphus-ui`) может иметь required=false: трейсинг fail-open."""
    cert = tmp_path / 'ca.pem'
    cert.write_text('cert', encoding='utf-8')
    env = {
        **_valid_env(),
        'PHOENIX_ENABLED': 'true',
        'PHOENIX_API_KEY': 'key',
        'PHOENIX_CA_CERTIFICATE': str(cert),
        'PHOENIX_REQUIRED': 'false',
        'PHOENIX_SERVICE_NAME': 'sisyphus-ui',
    }

    statuses = {item['check']: item['status'] for item in evaluate_env(env)}
    assert statuses['phoenix_required'] == 'ok'
    assert statuses['phoenix_ca'] == 'ok'


def test_invalid_phoenix_flag_is_reported_as_config_error() -> None:
    """Невалидный булев флаг Phoenix блокирует релиз понятной ошибкой конфига."""
    statuses = {item['check']: item['status'] for item in evaluate_env({**_valid_env(), 'PHOENIX_ENABLED': 'maybe'})}

    assert statuses['phoenix_config'] == 'blocked'


def _neutral_env(backend: str, **extra: str) -> dict[str, str]:
    """Собрать production-env с выбранным нейтральным backend'ом."""
    return {
        **_valid_env(),
        'OBSERVABILITY_BACKEND': backend,
        'OBSERVABILITY_ENABLED': 'true',
        **extra,
    }


def test_neutral_phoenix_requires_key_and_ca() -> None:
    """Neutral Phoenix проверяет ключ/CA и required так же, как legacy."""
    env = _neutral_env(
        'phoenix',
        OBSERVABILITY_PHOENIX__COLLECTOR_ENDPOINT='https://phoenix.example:6006',
    )

    statuses = {item['check']: item['status'] for item in evaluate_env(env)}
    assert statuses['phoenix_config'] == 'ok'
    assert statuses['phoenix_key'] == 'blocked'
    assert statuses['phoenix_ca'] == 'blocked'
    assert statuses['phoenix_required'] == 'ok'


def test_neutral_phoenix_ui_can_be_optional_in_prod(tmp_path: Path) -> None:
    """Neutral Phoenix для UI с `required=false` и валидным CA не блокируется."""
    cert = tmp_path / 'ca.pem'
    cert.write_text('cert', encoding='utf-8')
    env = _neutral_env(
        'phoenix',
        OBSERVABILITY_PHOENIX__COLLECTOR_ENDPOINT='https://phoenix.example:6006',
        OBSERVABILITY_PHOENIX__API_KEY='phoenix-key',
        OBSERVABILITY_PHOENIX__CA_CERTIFICATE=str(cert),
        OBSERVABILITY_SERVICE_NAME='sisyphus-ui',
        OBSERVABILITY_REQUIRED='false',
    )

    statuses = {item['check']: item['status'] for item in evaluate_env(env)}
    assert statuses['phoenix_config'] == 'ok'
    assert statuses['phoenix_key'] == 'ok'
    assert statuses['phoenix_ca'] == 'ok'
    assert statuses['phoenix_required'] == 'ok'


def test_langfuse_neutral_requires_project_secret_and_https() -> None:
    """Langfuse требует project+secret; внешний http и отсутствие полей блокируются."""
    base = _neutral_env('langfuse', OBSERVABILITY_LANGFUSE__BASE_URL='https://langfuse.example.test')
    missing = {item['check']: item['status'] for item in evaluate_env(base)}
    assert missing['langfuse_config'] == 'ok'
    assert missing['langfuse_project'] == 'blocked'
    assert missing['langfuse_secret_key'] == 'blocked'  # noqa: S105 - имя проверки, не пароль

    valid = {
        **base,
        'OBSERVABILITY_LANGFUSE__PROJECT_ID': 'project-1',
        'OBSERVABILITY_LANGFUSE__SECRET_KEY': 'sk-lf-secret',
    }
    statuses = {item['check']: item['status'] for item in evaluate_env(valid)}
    assert not any(status == 'blocked' for status in statuses.values())

    insecure = {**valid, 'OBSERVABILITY_LANGFUSE__BASE_URL': 'http://langfuse.example.test'}
    insecure_statuses = {item['check']: item['status'] for item in evaluate_env(insecure)}
    assert insecure_statuses['langfuse_config'] == 'blocked'


def test_langfuse_ca_is_validated_only_when_configured(tmp_path: Path) -> None:
    """При заданном CA Langfuse проверяется его читаемость."""
    valid = _neutral_env(
        'langfuse',
        OBSERVABILITY_LANGFUSE__BASE_URL='https://langfuse.example.test',
        OBSERVABILITY_LANGFUSE__PROJECT_ID='project-1',
        OBSERVABILITY_LANGFUSE__SECRET_KEY='sk-lf-secret',  # noqa: S106 - тестовая заглушка
    )
    no_ca = {item['check']: item['status'] for item in evaluate_env(valid)}
    assert no_ca['langfuse_ca'] == 'ok'

    missing_ca = {**valid, 'OBSERVABILITY_LANGFUSE__CA_CERTIFICATE': str(tmp_path / 'missing.pem')}
    blocked = {item['check']: item['status'] for item in evaluate_env(missing_ca)}
    assert blocked['langfuse_ca'] == 'blocked'


def test_mlflow_neutral_requires_experiment_and_external_key() -> None:
    """MLflow требует experiment_id; внешний endpoint — ещё и API key."""
    local_missing = {item['check']: item['status'] for item in evaluate_env(_neutral_env('mlflow'))}
    assert local_missing['mlflow_config'] == 'ok'
    assert local_missing['mlflow_experiment_id'] == 'blocked'
    assert local_missing['mlflow_api_key'] == 'ok'

    external_missing = {
        item['check']: item['status']
        for item in evaluate_env(
            _neutral_env(
                'mlflow',
                OBSERVABILITY_MLFLOW__BASE_URL='https://mlflow.example.test',
                OBSERVABILITY_MLFLOW__EXPERIMENT_ID='42',
            )
        )
    }
    assert external_missing['mlflow_api_key'] == 'blocked'

    valid = _neutral_env(
        'mlflow',
        OBSERVABILITY_MLFLOW__BASE_URL='https://mlflow.example.test',
        OBSERVABILITY_MLFLOW__EXPERIMENT_ID='42',
        OBSERVABILITY_MLFLOW__API_KEY='mlflow-key',
    )
    statuses = {item['check']: item['status'] for item in evaluate_env(valid)}
    assert not any(status == 'blocked' for status in statuses.values())


def test_opik_neutral_requires_key_project_and_workspace() -> None:
    """Opik требует API key, project и workspace."""
    missing = {item['check']: item['status'] for item in evaluate_env(_neutral_env('opik'))}
    assert missing['opik_config'] == 'ok'
    assert missing['opik_api_key'] == 'blocked'
    assert missing['opik_project'] == 'blocked'
    assert missing['opik_workspace'] == 'blocked'

    valid = _neutral_env(
        'opik',
        OBSERVABILITY_OPIK__BASE_URL='https://api.comet.com',
        OBSERVABILITY_OPIK__API_KEY='opik-key',
        OBSERVABILITY_OPIK__PROJECT_NAME='project-1',
        OBSERVABILITY_OPIK__WORKSPACE='workspace-1',
    )
    statuses = {item['check']: item['status'] for item in evaluate_env(valid)}
    assert not any(status == 'blocked' for status in statuses.values())


def test_unknown_neutral_backend_is_blocked_without_phoenix_fallback() -> None:
    """Неизвестный backend блокируется и не проверяется как Phoenix."""
    env = _neutral_env('unknown', PHOENIX_ENABLED='true')

    checks = evaluate_env(env)
    statuses = {item['check']: item['status'] for item in checks}
    assert statuses['observability_backend'] == 'blocked'
    assert 'phoenix_config' not in statuses


def test_disabled_neutral_observability_skips_backend_requirements() -> None:
    """Выключенный слой не требует ключей и коллектора."""
    env = {
        **_valid_env(),
        'OBSERVABILITY_ENABLED': 'false',
        'OBSERVABILITY_BACKEND': 'langfuse',
        'PHOENIX_ENABLED': 'true',
    }

    statuses = {item['check']: item['status'] for item in evaluate_env(env)}
    assert statuses['langfuse_config'] == 'ok'
    assert not any(str(name).startswith('langfuse_') and status == 'blocked' for name, status in statuses.items())


def test_neutral_preflight_does_not_echo_secrets() -> None:
    """Отчёт preflight не повторяет значения секретов backend'ов."""
    secret = 'sk-lf-super-secret-value'  # noqa: S105 - тестовая заглушка
    env = _neutral_env(
        'langfuse',
        OBSERVABILITY_LANGFUSE__BASE_URL='https://langfuse.example.test',
        OBSERVABILITY_LANGFUSE__SECRET_KEY=secret,
    )
    rendered = str(evaluate_env(env))

    assert secret not in rendered


def test_sanitize_error_hides_dsn_and_password() -> None:
    """DSN и пароль не попадают в stderr."""
    dsn = 'postgresql://user:topsecret@db:5432/app'
    message = sanitize_error(RuntimeError(f'не удалось подключиться к {dsn}'), dsn)

    assert 'topsecret' not in message
    assert dsn not in message


def test_public_registration_in_prod_requires_allow_flag() -> None:
    """`ENABLED=1` без `ALLOW_PUBLIC=1` — половинчатая настройка, релиз блокируется."""
    checks = evaluate_env({**_valid_env(), 'SISYPHUS_REGISTRATION_ENABLED': '1'})

    statuses = {item['check']: item['status'] for item in checks}
    assert statuses['registration_public'] == 'blocked'


def test_reflex_secret_key_blocks_empty_short_and_placeholder_values() -> None:
    """Дефолтный/короткий/пустой ключ подписи сессий Reflex блокирует релиз."""
    values = (
        None,
        '',
        'short-secret',
        'prodlike-stand-only-not-a-secret-0123456789abcdef',
        '<32+ bytes hex from secrets.token_hex(32)>',
    )
    for value in values:
        env = dict(_valid_env())
        if value is None:
            env.pop('REFLEX_SECRET_KEY', None)
        else:
            env['REFLEX_SECRET_KEY'] = value
        statuses = {item['check']: item['status'] for item in evaluate_env(env)}
        assert statuses['reflex_secret_key'] == 'blocked', value  # noqa: S105 - тестовые значения ключа


def test_application_key_blocks_empty_and_placeholder_values() -> None:
    """Без мастер-ключа или с заглушкой production-preflight не ready."""
    for value in (None, ' ', 'changeme', '<application-key>'):
        env = dict(_valid_env())
        if value is None:
            env.pop('APPLICATION_KEY', None)
        else:
            env['APPLICATION_KEY'] = value
        statuses = {item['check']: item['status'] for item in evaluate_env(env)}
        assert statuses['application_key'] == 'blocked', value


def test_s3_credentials_block_empty_and_known_defaults() -> None:
    """Дефолтные креды S3 из compose/sample блокируют релиз."""
    cases = (
        {'STORAGE_S3__ACCESS_KEY': 'sisyphus', 'SISYPHUS_S3_ACCESS_KEY': 'sisyphus'},
        {'STORAGE_S3__SECRET_KEY': 'sisyphus_storage_pass', 'SISYPHUS_S3_SECRET_KEY': 'sisyphus_storage_pass'},
        {'STORAGE_S3__ACCESS_KEY': '', 'SISYPHUS_S3_ACCESS_KEY': ''},
        {'STORAGE_S3__SECRET_KEY': '', 'SISYPHUS_S3_SECRET_KEY': ''},
    )
    for override in cases:
        env = {**_valid_env(), **override}
        statuses = {item['check']: item['status'] for item in evaluate_env(env)}
        assert statuses['s3_credentials'] == 'blocked', override


def test_preflight_reasons_do_not_echo_secret_values() -> None:
    """Отчёт preflight не повторяет значения секретов и дефолтов."""
    env = {
        **_valid_env(),
        'REFLEX_SECRET_KEY': 'prodlike-stand-only-not-a-secret-0123456789abcdef',
        'APPLICATION_KEY': 'changeme',
        'STORAGE_S3__ACCESS_KEY': 'sisyphus',
        'STORAGE_S3__SECRET_KEY': 'sisyphus_storage_pass',
    }
    checks = evaluate_env(env)
    rendered = str(checks)

    for secret in (
        'prodlike-stand-only-not-a-secret-0123456789abcdef',
        'sisyphus_storage_pass',
        'changeme',
    ):
        assert secret not in rendered


def test_public_registration_in_prod_passes_with_both_flags() -> None:
    """Два явных флага открывают регистрацию и не блокируют preflight."""
    checks = evaluate_env(
        {
            **_valid_env(),
            'SISYPHUS_REGISTRATION_ENABLED': '1',
            'SISYPHUS_REGISTRATION_ALLOW_PUBLIC': '1',
        }
    )

    statuses = {item['check']: item['status'] for item in checks}
    assert statuses['registration_public'] == 'ok'


def test_registration_default_is_closed_in_prod() -> None:
    """Без явного включения production-preflight не требует публичной регистрации."""
    statuses = {item['check']: item['status'] for item in evaluate_env(_valid_env())}

    assert statuses['registration_public'] == 'ok'


@pytest.mark.parametrize(
    ('override', 'check'),
    [
        ({'PERSISTENCE_AUTO_SETUP': 'true'}, 'persistence_config'),
        ({'STORAGE_BACKEND': 'postgres'}, 'storage_config'),
        ({'STORAGE_ALLOW_DB_FALLBACK': 'true'}, 'storage_config'),
        ({'STORAGE_S3__ENDPOINT_URL': ''}, 'storage_config'),
    ],
)
def test_production_config_invariants_are_checked_by_base_config(
    override: dict[str, str],
    check: str,
) -> None:
    """PERSISTENCE/STORAGE prod-нарушения блокируются pydantic-инвариантами конфигов."""
    statuses = {item['check']: item['status'] for item in evaluate_env({**_valid_env(), **override})}

    assert statuses[check] == 'blocked'


def test_explicit_env_file_overrides_auto_but_process_env_wins(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Приоритет preflight: переменные процесса > явный `--env-file` > auto-файлы."""
    auto = tmp_path / 'auto.env'
    auto.write_text('SISYPHUS_TEST_LAYER=auto\nSISYPHUS_AUTO_ONLY=1\n', encoding='utf-8')
    explicit = tmp_path / 'explicit.env'
    explicit.write_text(
        'SISYPHUS_TEST_LAYER=explicit\nSISYPHUS_PROCESS_WINS=from-file\n',
        encoding='utf-8',
    )
    for name in ('SISYPHUS_TEST_LAYER', 'SISYPHUS_AUTO_ONLY', 'SISYPHUS_PROCESS_WINS'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('SISYPHUS_PROCESS_WINS', 'from-process')

    paths = production_preflight.env_file_paths((auto,), explicit)
    load_env_files(paths)

    assert os.environ['SISYPHUS_TEST_LAYER'] == 'explicit'
    assert os.environ['SISYPHUS_AUTO_ONLY'] == '1'
    assert os.environ['SISYPHUS_PROCESS_WINS'] == 'from-process'
