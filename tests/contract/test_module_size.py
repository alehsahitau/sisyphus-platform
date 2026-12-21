"""Контракт размера модулей: новые god-файлы не появляются, долг только тает.

Проверка идёт через `scripts/quality/module_size.py`: файлы > `MAX_LINES`
вне allowlist, рост потолка, закрытый долг, отсутствующий путь и неизвестный
паттерн — ошибки; CI-гейт `gate` запускает ту же команду отдельным шагом.
"""

from __future__ import annotations

from pathlib import Path

from scripts.quality import module_size

_WORKFLOW = Path(__file__).resolve().parents[2] / '.github' / 'workflows' / 'audit.yml'


def test_module_size_policy_has_no_violations() -> None:
    """Репозиторий соблюдает порог, потолки и allowlist текущего долга."""
    assert module_size.scan(module_size.REPO_ROOT) == []


def test_ci_gate_runs_module_size_check() -> None:
    """Обязательный `gate` CI запускает проверку монолитов отдельной командой."""
    workflow = _WORKFLOW.read_text(encoding='utf-8')

    assert 'scripts/quality/module_size.py --check' in workflow
