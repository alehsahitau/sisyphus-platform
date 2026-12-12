"""Канонические пути артефактов аудита.

Все отчёты живут в `logs/devtools/audit/`: каталог в `.gitignore`, очищается
одной командой и не засоряет корень репозитория.
"""

from __future__ import annotations

from pathlib import Path

__all__ = [
    'ARTIFACT_ROOT',
    'MUTATION_LOG',
    'OSV_REPORT',
    'PERF_REPORT',
    'REQUIREMENTS_ALL',
    'REQUIREMENTS_DEVTOOLS_ALL',
    'REQUIREMENTS_DEVTOOLS_RUNTIME',
    'REQUIREMENTS_RUNTIME',
    'ROOT',
    'SBOM',
    'SUMMARY_JSON',
    'SUMMARY_MD',
    'artifact',
    'clean',
    'ensure',
    'write',
]

ROOT = Path(__file__).resolve().parents[2]
ARTIFACT_ROOT = ROOT / 'logs' / 'devtools' / 'audit'

SUMMARY_MD = ARTIFACT_ROOT / 'summary.md'
SUMMARY_JSON = ARTIFACT_ROOT / 'summary.json'
SBOM = ARTIFACT_ROOT / 'sbom.json'
OSV_REPORT = ARTIFACT_ROOT / 'osv-report.json'
PERF_REPORT = ARTIFACT_ROOT / 'perf-report.json'
REQUIREMENTS_RUNTIME = ARTIFACT_ROOT / 'requirements-runtime.txt'
REQUIREMENTS_ALL = ARTIFACT_ROOT / 'requirements-all.txt'
REQUIREMENTS_DEVTOOLS_RUNTIME = ARTIFACT_ROOT / 'requirements-devtools-runtime.txt'
REQUIREMENTS_DEVTOOLS_ALL = ARTIFACT_ROOT / 'requirements-devtools-all.txt'
MUTATION_LOG = ARTIFACT_ROOT / 'mutation.log'


def ensure() -> Path:
    """Создать каталог артефактов и вернуть его."""
    ARTIFACT_ROOT.mkdir(parents=True, exist_ok=True)
    return ARTIFACT_ROOT


def artifact(name: str) -> Path:
    """Путь артефакта по имени внутри каталога аудита."""
    ensure()
    return ARTIFACT_ROOT / name


def write(name: str, text: str) -> Path:
    """Записать артефакт, восстанавливая каталог, если его удалили параллельно."""
    path = artifact(name)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def clean() -> None:
    """Удалить все артефакты аудита."""
    import shutil  # noqa: PLC0415 - нужен только для очистки

    shutil.rmtree(ARTIFACT_ROOT, ignore_errors=True)
