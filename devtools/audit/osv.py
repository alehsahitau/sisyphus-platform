"""OSV-аудит зависимостей: Python (`uv.lock`) и npm (`reflex.lock/bun.lock`).

`pip-audit` покрывает только Python, поэтому frontend-зависимости иначе остаются
без проверки. Координаты берутся из lock-файлов, ответ — пакетным запросом OSV.
"""

from __future__ import annotations

import json
import re
import tomllib
import urllib.request
from typing import TYPE_CHECKING, Any

from devtools.audit.paths import ROOT

if TYPE_CHECKING:
    from collections.abc import Sequence
    from pathlib import Path

__all__ = [
    'OSV_IGNORED',
    'collect',
    'format_report',
    'is_ignored',
    'npm_packages',
    'packages',
    'python_packages',
    'query_osv',
]

OSV_BATCH = 'https://api.osv.dev/v1/querybatch'

#: Принятые риски аудита — почему записи ниже игнорируются: обновление
#: ломает сборку, либо патч-релиза не существует и вход доверенный.

#: minimatch 10.2.6 пиннут fs-routes (`^10.2.5`), фиксы только в 11.0.8:
#: обновление ломает route config; риск — DoS по glob при статической
#: генерации маршрутов.

#: orjson 3.13.0 (транзитив langgraph-checkpoint, публикация 2026-12-10):
#: патч-релиза нет; обрабатываются только самописанные чекпоинты из
#: собственной БД. Пересмотр при выходе фикса либо смене сериализатора.

#: pillow 13.0.0 (dev-зависимость визуальных тестов, публикация 2026-12-22):
#: фикса нет; ImageMath-вектор требует недоверенного TIFF, а тесты сравнивают
#: только собственные PNG. Пересмотр при выходе фикса либо обновлении pillow.
OSV_IGNORED = frozenset(
    {
        'GHSA-c859-jr93-m5j4',
        'GHSA-g3hv-75wg-m249',
        'GHSA-rr9w-vmjp-9cg9',
        'PYSEC-2026-4403',
        'PYSEC-2026-4404',
        'PYSEC-2026-4405',
        'PYSEC-2026-4406',
    }
)

#: Lock-файлы обоих проектов: приложение и devtools/agent (свой uv/bun).
PYTHON_LOCKS = (ROOT / 'uv.lock', ROOT / 'devtools' / 'agent' / 'uv.lock')
NPM_LOCKS = (ROOT / 'reflex.lock' / 'bun.lock', ROOT / 'devtools' / 'agent' / 'bun.lock')


def python_packages(path: Path | None = None) -> list[tuple[str, str]]:
    """Координаты Python-пакетов из registry-источников lock-файла."""
    source = path or (ROOT / 'uv.lock')
    data = tomllib.loads(source.read_text(encoding='utf-8'))
    return [(pkg['name'], pkg['version']) for pkg in data.get('package', []) if 'registry' in (pkg.get('source') or {})]


def npm_packages(path: Path | None = None) -> list[tuple[str, str]]:
    """Координаты npm-пакетов из bun-lock (JSONC: убираем trailing comma)."""
    source = path or (ROOT / 'reflex.lock' / 'bun.lock')
    raw = source.read_text(encoding='utf-8')
    data: dict[str, Any] = json.loads(re.sub(r',(\s*[}\]])', r'\1', raw))
    packages: list[tuple[str, str]] = []
    for entry in (data.get('packages') or {}).values():
        coordinate = entry[0] if isinstance(entry, list) and entry else ''
        name, _, version = str(coordinate).rpartition('@')
        if name and version and not version.startswith(('workspace', 'latest')):
            packages.append((name, version))
    return packages


def packages() -> list[tuple[str, str, str]]:
    """Все координаты `(ecosystem, name, version)` из lock-файлов проекта.

    Дубли внутри одного экосистемы схлопываются: в bun-lock один пакет может
    встречаться и как top-level, и как nested-зависимость.
    """
    found: dict[tuple[str, str, str], None] = {}
    for path in PYTHON_LOCKS:
        for name, version in python_packages(path):
            found[('PyPI', name, version)] = None
    for path in NPM_LOCKS:
        for name, version in npm_packages(path):
            found[('npm', name, version)] = None
    return list(found)


def _fixed_versions(vuln: dict[str, Any]) -> tuple[str, ...]:
    """Собрать версии фикса из affected.ranges."""
    fixed: list[str] = []
    for affected in vuln.get('affected') or []:
        for item in affected.get('ranges') or []:
            for event in item.get('events') or []:
                if 'fixed' in event:
                    fixed.append(str(event['fixed']))
    return tuple(dict.fromkeys(fixed))


def _post(packages: Sequence[tuple[str, str]], ecosystem: str) -> list[dict[str, Any]]:
    """Спросить OSV батчем и вернуть уязвимости с версией фикса."""
    findings: list[dict[str, Any]] = []
    for start in range(0, len(packages), 500):
        chunk = list(packages[start : start + 500])
        body = {
            'queries': [
                {'package': {'name': name, 'ecosystem': ecosystem}, 'version': version} for name, version in chunk
            ]
        }
        request = urllib.request.Request(
            OSV_BATCH,
            data=json.dumps(body).encode('utf-8'),
            headers={'Content-Type': 'application/json'},
        )
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - фиксированный https-эндпоинт
            payload = json.loads(response.read())
        for (name, version), result in zip(chunk, payload.get('results', []), strict=False):
            for vuln in result.get('vulns', []) or []:
                findings.append(
                    {
                        'ecosystem': ecosystem,
                        'package': name,
                        'version': version,
                        'id': str(vuln.get('id') or ''),
                        'aliases': list(vuln.get('aliases') or ()),
                        'summary': str(vuln.get('summary') or '').strip(),
                        'fixed': list(_fixed_versions(vuln)),
                    }
                )
    return findings


def query_osv(packages: Sequence[tuple[str, str]], ecosystem: str) -> list[dict[str, Any]]:
    """Публичная обёртка запроса к OSV."""
    return _post(packages, ecosystem)


def collect() -> list[dict[str, Any]]:
    """Проверить оба проекта и вернуть все найденные уязвимости."""
    by_ecosystem: dict[str, list[tuple[str, str]]] = {}
    for ecosystem, name, version in packages():
        by_ecosystem.setdefault(ecosystem, []).append((name, version))
    findings: list[dict[str, Any]] = []
    for ecosystem, coordinates in by_ecosystem.items():
        findings.extend(query_osv(coordinates, ecosystem))
    return findings


def is_ignored(finding: dict[str, Any]) -> bool:
    """Принятый риск сопоставляется и по id, и по alias (CVE может быть primary)."""
    if finding['id'] in OSV_IGNORED:
        return True
    return any(str(alias) in OSV_IGNORED for alias in finding.get('aliases') or ())


def format_report(findings: Sequence[dict[str, Any]]) -> str:
    """Человекочитаемый отчёт: блокирующие находки и принятые риски."""
    blocking = [item for item in findings if not is_ignored(item)]
    accepted = [item for item in findings if is_ignored(item)]
    lines = [f'проверено пакетов: {len(packages())}']
    for item in sorted(blocking, key=lambda entry: (entry['package'], entry['id'])):
        fixed = ', '.join(item['fixed']) or 'нет фикса'
        lines.append(
            f'[{item["ecosystem"]}] {item["package"]}@{item["version"]} {item["id"]} — {item["summary"]} (fix: {fixed})'
        )
    for item in accepted:
        lines.append(f'ACCEPTED [{item["ecosystem"]}] {item["package"]}@{item["version"]} {item["id"]}')
    if not blocking:
        lines.append('уязвимостей не найдено')
    return '\n'.join(lines) + '\n'
