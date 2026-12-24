"""Периметр compose: Phoenix и БД не выходят в сеть, prod-like закрыт прокси.

Локально Phoenix работает без auth, поэтому его порты обязаны быть loopback.
На prod-like стенде auth включён, Phoenix доступен только внутри docker-сети
через TLS-прокси, а единственная публикация без loopback — UI-прокси 8443.
Тесты читают compose-файлы и конфиг прокси, контейнеры не запускаются.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, cast

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = _ROOT / 'docker-compose.yml'
_PROD_LIKE = _ROOT / 'compose.prod-like.yml'
_DOCKERFILE = _ROOT / 'Dockerfile'
_DEPLOYMENT_DOC = _ROOT / 'docs' / 'arch' / 'deployment.md'
_PHOENIX_TLS_CONF = _ROOT / 'deploy/nginx/phoenix-tls.conf'

#: (сервис, host_ip, published, target)
_EXPECTED = {
    ('db', '127.0.0.1', '5432', '5432'),
    ('phoenix', '127.0.0.1', '6006', '6006'),
    ('phoenix', '127.0.0.1', '4317', '4317'),
}

#: Публикации prod-like: наружу только UI-прокси, Phoenix и БД — loopback.
_PROD_LIKE_EXPECTED = {
    ('postgres-app', '127.0.0.1', '55432', '5432'),
    ('pgbouncer', '127.0.0.1', '56432', '5432'),
    ('phoenix', '127.0.0.1', '16006', '6006'),
    ('nginx', '', '8443', '8443'),
}

#: Все прикладные сервисы стенда (общие границы: cookie, отсутствие network_mode).
_PROD_LIKE_APP_SERVICES = ('ui', 'run-worker-1', 'run-worker-2', 'memory-worker')

#: Процессы, которые вызывают `setup_tracing` и экспортируют трейсы.
_PROD_LIKE_TRACING_SERVICES = ('run-worker-1', 'run-worker-2', 'memory-worker')


def _services(compose: Path = _COMPOSE) -> dict[str, Any]:
    """Разобрать compose-файл без запуска compose."""
    data = yaml.safe_load(compose.read_text(encoding='utf-8'))
    return cast('dict[str, Any]', data['services'])


def _mapping(entry: object) -> tuple[str, str, str]:
    """Свести short- и long-синтаксис порта к `(host_ip, published, target)`."""
    if isinstance(entry, dict):
        return (
            str(entry.get('host_ip') or ''),
            str(entry.get('published') or ''),
            str(entry.get('target') or ''),
        )
    if isinstance(entry, str):
        parts = entry.rsplit(':', 2)
        if len(parts) == 3:
            return parts[0], parts[1], parts[2]
        if len(parts) == 2:
            return '', parts[0], parts[1]
        return '', '', parts[0]
    raise AssertionError(f'неизвестная запись порта: {entry!r}')


def test_local_compose_publishes_db_and_phoenix_on_loopback_only() -> None:
    """Порты БД и Phoenix привязаны к `127.0.0.1`, лишних публикаций нет."""
    services = _services()

    actual: set[tuple[str, str, str, str]] = set()
    for service in ('db', 'phoenix'):
        for entry in services[service].get('ports', []):
            actual.add((service, *_mapping(entry)))

    assert actual == _EXPECTED


def test_prod_like_publishes_only_ui_proxy_to_lan() -> None:
    """Наружу открыт только TLS-прокси UI; Phoenix и БД — на loopback."""
    services = _services(_PROD_LIKE)

    actual: set[tuple[str, str, str, str]] = set()
    for name, service in services.items():
        for entry in service.get('ports', []):
            actual.add((name, *_mapping(entry)))

    assert actual == _PROD_LIKE_EXPECTED


def test_prod_like_phoenix_requires_auth_and_tls_proxy() -> None:
    """Phoenix на стенде закрыт auth, приложение ходит только через TLS-прокси."""
    services = _services(_PROD_LIKE)

    phoenix_env = cast('dict[str, str]', services['phoenix']['environment'])
    assert phoenix_env['PHOENIX_ENABLE_AUTH'] == 'true'
    assert phoenix_env['PHOENIX_SECRET'] != phoenix_env['PHOENIX_ADMIN_SECRET']

    # TLS-прокси не публикуется на хост: он доступен только внутри сети.
    assert 'ports' not in services['phoenix-tls']

    for name in _PROD_LIKE_TRACING_SERVICES:
        env = cast('dict[str, str]', services[name]['environment'])
        assert env['PHOENIX_COLLECTOR_ENDPOINT'] == 'https://phoenix-tls:6006'
        assert env['PHOENIX_API_KEY']

    assert not any('network_mode' in service for service in services.values())


def test_prod_like_ui_initializes_fail_open_tracing_without_collector_dependency() -> None:
    """UI получает endpoint/key/CA/проект и service name, но не ждёт healthy phoenix-tls."""
    services = _services(_PROD_LIKE)
    env = cast('dict[str, Any]', services['ui']['environment'])

    assert env['PHOENIX_ENABLED'] == 'true'
    assert env['PHOENIX_COLLECTOR_ENDPOINT'] == 'https://phoenix-tls:6006'
    assert env['PHOENIX_PROJECT_NAME'] == 'sisyphus-prodlike'
    assert env['PHOENIX_API_KEY']
    assert env['PHOENIX_CA_CERTIFICATE'] == '/certs/server.crt'
    assert env['OTEL_EXPORTER_OTLP_CERTIFICATE'] == '/certs/server.crt'
    assert env['PHOENIX_SERVICE_NAME'] == 'sisyphus-ui'
    assert env['PHOENIX_REQUIRED'] == 'false'
    for key in ('PHOENIX_ENABLED', 'PHOENIX_PROJECT_NAME', 'PHOENIX_API_KEY', 'PHOENIX_CA_CERTIFICATE'):
        assert env.get(key) is not None

    volumes = cast('list[Any]', services['ui']['volumes'])
    assert any(str(item).startswith('certs:/certs') for item in volumes)
    depends = cast('dict[str, dict[str, str]]', services['ui']['depends_on'])
    assert 'phoenix-tls' not in depends


def test_prod_like_phoenix_tls_proxies_to_internal_service() -> None:
    """TLS-прокси слушает 6006 и пересылает запросы во внутренний Phoenix."""
    conf = _PHOENIX_TLS_CONF.read_text(encoding='utf-8')

    assert 'listen 6006 ssl;' in conf
    assert 'set $phoenix_upstream phoenix:6006;' in conf
    assert 'proxy_pass http://$phoenix_upstream;' in conf


def test_prod_like_enforces_required_phoenix_and_secure_cookie() -> None:
    """Stand не перекрывает required=true и стартует только с healthy Phoenix."""
    services = _services(_PROD_LIKE)

    for name in _PROD_LIKE_TRACING_SERVICES:
        env = cast('dict[str, str]', services[name]['environment'])
        assert env['PHOENIX_REQUIRED'] == 'true'
        depends = cast('dict[str, dict[str, str]]', services[name]['depends_on'])
        assert depends['phoenix-tls']['condition'] == 'service_healthy'

    for name in _PROD_LIKE_APP_SERVICES:
        env = cast('dict[str, str]', services[name]['environment'])
        assert env['SISYPHUS_SESSION_COOKIE_SECURE'] == '1'

    tls_depends = cast('dict[str, dict[str, str]]', services['phoenix-tls']['depends_on'])
    assert tls_depends['phoenix']['condition'] == 'service_healthy'


def test_prod_like_uses_single_s3_credential_source_for_app_and_s3() -> None:
    """App и SeaweedFS читают одни и те же STORAGE_S3__* (dev-дефолты стенда)."""
    services = _services(_PROD_LIKE)
    s3_env = cast('dict[str, str]', services['s3']['environment'])
    expected_access = '${STORAGE_S3__ACCESS_KEY:-sisyphus}'
    expected_secret = '${STORAGE_S3__SECRET_KEY:-sisyphus_storage_pass}'  # noqa: S105 - dev-заглушка

    for name in (*_PROD_LIKE_APP_SERVICES, 'storage-init'):
        env = cast('dict[str, str]', services[name]['environment'])
        assert env['STORAGE_S3__ACCESS_KEY'] == expected_access
        assert env['STORAGE_S3__SECRET_KEY'] == expected_secret

    assert s3_env['AWS_ACCESS_KEY_ID'] == expected_access
    assert s3_env['AWS_SECRET_ACCESS_KEY'] == expected_secret


def test_local_compose_uses_same_storage_s3_credential_source() -> None:
    """Локальный compose также интерполирует единое имя STORAGE_S3__*."""
    s3_env = cast('dict[str, str]', _services()['s3']['environment'])

    assert s3_env['AWS_ACCESS_KEY_ID'] == '${STORAGE_S3__ACCESS_KEY:-sisyphus}'
    assert s3_env['AWS_SECRET_ACCESS_KEY'] == '${STORAGE_S3__SECRET_KEY:-sisyphus_storage_pass}'  # noqa: S105 - dev-заглушка


def test_dockerfile_copies_uv_binaries_from_donor_root() -> None:
    """Закреплённый образ uv хранит бинарники в `/uv` и `/uvx`, а не в `/usr/local/bin`."""
    text = _DOCKERFILE.read_text(encoding='utf-8')

    match = re.search(
        r'^COPY --from=ghcr\.io/astral-sh/uv@sha256:[0-9a-f]{64} /uv /uvx /usr/local/bin/$',
        text,
        re.MULTILINE,
    )

    assert match is not None


def test_deployment_docs_prod_like_command_passes_env_file() -> None:
    """Ручная команда prod-like синхронна с Makefile: получает `--env-file`."""
    text = _DEPLOYMENT_DOC.read_text(encoding='utf-8')

    assert 'docker compose --env-file environment/.env.prod -f compose.prod-like.yml up -d --build' in text


def test_make_build_packages_all_prod_like_application_images() -> None:
    """`make build` собирает все прикладные образы prod-like контура из текущего дерева."""
    # Arrange
    makefile = (_ROOT / 'Makefile').read_text(encoding='utf-8')
    services = _services(_PROD_LIKE)
    built = {name: service for name, service in services.items() if 'build' in service}
    expected_targets = {'migrate', 'ui', 'worker', 'memory-worker'}
    expected_images = {
        'sisyphus-migrate:prodlike',
        'sisyphus-ui:prodlike',
        'sisyphus-worker:prodlike',
        'sisyphus-memory-worker:prodlike',
    }

    # Act
    targets = {service['build']['target'] for service in built.values()}
    images = {service['image'] for service in built.values()}
    build_recipe = makefile.split('\nbuild: env-prod\n', 1)[1].split('\n\n', 1)[0]
    phony = next(line for line in makefile.splitlines() if line.startswith('.PHONY:'))

    # Assert
    assert targets == expected_targets
    assert images == expected_images
    assert '$(STAND_COMPOSE) build' in build_recipe
    assert 'build' in phony.split()
    assert 'stand-build: build' in makefile
    assert 'make.exe build' in _DEPLOYMENT_DOC.read_text(encoding='utf-8')
