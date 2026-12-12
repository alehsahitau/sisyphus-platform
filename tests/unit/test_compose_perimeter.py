"""Периметр compose: Phoenix и БД не выходят в сеть, prod-like закрыт прокси.

Локально Phoenix работает без auth, поэтому его порты обязаны быть loopback.
На prod-like стенде auth включён, Phoenix доступен только внутри docker-сети
через TLS-прокси, а единственная публикация без loopback — UI-прокси 8443.
Тесты читают compose-файлы и конфиг прокси, контейнеры не запускаются.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import yaml

_ROOT = Path(__file__).resolve().parents[2]
_COMPOSE = _ROOT / 'docker-compose.yml'
_PROD_LIKE = _ROOT / 'compose.prod-like.yml'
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


def test_prod_like_ui_does_not_depend_on_phoenix() -> None:
    """UI не пишет спаны: не получает PHOENIX_* и стартует без коллектора."""
    services = _services(_PROD_LIKE)
    env = cast('dict[str, Any]', services['ui']['environment'])

    for key in (
        'PHOENIX_ENABLED',
        'PHOENIX_REQUIRED',
        'PHOENIX_COLLECTOR_ENDPOINT',
        'PHOENIX_PROJECT_NAME',
        'PHOENIX_API_KEY',
        'PHOENIX_CA_CERTIFICATE',
        'OTEL_EXPORTER_OTLP_CERTIFICATE',
    ):
        assert env.get(key) is None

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
