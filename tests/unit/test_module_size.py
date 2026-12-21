"""Тесты политики размера модулей (`scripts/quality/module_size.py`).

Синтетическое дерево доказывает, что новый монолит, рост долга, закрытый
долг и отсутствующий путь из allowlist дают разные находки, а CLI возвращает
коды 0/1. Проверка репозитория закреплена отдельным контрактным тестом.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from scripts.quality import module_size as policy

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _write_module(root: Path, relative: str, lines: int) -> Path:
    """Создать Python-файл с указанным числом строк."""
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('x = 1\n' * lines, encoding='utf-8')
    return path


def _rules(findings: list[policy.Finding]) -> list[str]:
    return [item.rule for item in findings]


def test_new_monolith_outside_allowlist_is_reported(tmp_path: Path) -> None:
    """Новый файл сверх порога валит проверку правилом M1."""
    # Arrange
    _write_module(tmp_path, 'src/app/big.py', policy.MAX_LINES + 1)

    # Act
    findings = policy.scan(tmp_path, known={})

    # Assert
    assert _rules(findings) == ['M1']
    assert findings[0].error is True


def test_allowlisted_monolith_below_ceiling_passes(tmp_path: Path) -> None:
    """Текущий долг в пределах потолка допустим до отдельного распила."""
    # Arrange
    _write_module(tmp_path, 'src/app/big.py', policy.MAX_LINES + 5)
    known = {'src/app/big.py': policy.MonolithPolicy(ceiling=policy.MAX_LINES + 5, pattern='component-sections')}

    # Act
    findings = policy.scan(tmp_path, known=known)

    # Assert
    assert findings == []


def test_growing_monolith_is_reported(tmp_path: Path) -> None:
    """Рост файла выше потолка запрещён правилом M1."""
    # Arrange
    _write_module(tmp_path, 'src/app/big.py', policy.MAX_LINES + 6)
    known = {'src/app/big.py': policy.MonolithPolicy(ceiling=policy.MAX_LINES + 5, pattern='component-sections')}

    # Act
    findings = policy.scan(tmp_path, known=known)

    # Assert
    assert _rules(findings) == ['M1']
    assert 'потолка' in findings[0].detail


def test_closed_debt_requires_removing_allowlist_entry(tmp_path: Path) -> None:
    """Файл ниже порога должен быть удалён из allowlist — правило M2."""
    # Arrange
    _write_module(tmp_path, 'src/app/small.py', policy.MAX_LINES)
    known = {'src/app/small.py': policy.MonolithPolicy(ceiling=policy.MAX_LINES + 5, pattern='component-sections')}

    # Act
    findings = policy.scan(tmp_path, known=known)

    # Assert
    assert _rules(findings) == ['M2']


def test_missing_allowlist_path_is_reported(tmp_path: Path) -> None:
    """Удалённый файл из allowlist не проходит молча — правило M3."""
    # Arrange
    (tmp_path / 'src').mkdir()
    known = {'src/app/missing.py': policy.MonolithPolicy(ceiling=2000, pattern='component-sections')}

    # Act
    findings = policy.scan(tmp_path, known=known)

    # Assert
    assert _rules(findings) == ['M3']


def test_unknown_pattern_is_reported(tmp_path: Path) -> None:
    """Паттерн распила должен входить в PATTERNS — правило M4."""
    # Arrange
    _write_module(tmp_path, 'src/app/big.py', policy.MAX_LINES + 5)
    known = {'src/app/big.py': policy.MonolithPolicy(ceiling=policy.MAX_LINES + 5, pattern='unknown')}

    # Act
    findings = policy.scan(tmp_path, known=known)

    # Assert
    assert _rules(findings) == ['M4']


def test_cli_check_returns_nonzero_for_violation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """CLI `--check` возвращает 1 и печатает находку для нового монолита."""
    # Arrange
    _write_module(tmp_path, 'src/app/big.py', policy.MAX_LINES + 1)
    monkeypatch.setattr(policy, 'MONOLITHS', {})

    # Act
    code = policy.main(['--check', '--root', str(tmp_path)])

    # Assert
    assert code == 1
    assert '[M1]' in capsys.readouterr().out


def test_cli_check_returns_zero_for_clean_tree(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CLI `--check` возвращает 0 на дереве без новых монолитов."""
    # Arrange
    _write_module(tmp_path, 'src/app/ok.py', 10)
    monkeypatch.setattr(policy, 'MONOLITHS', {})

    # Act
    code = policy.main(['--check', '--root', str(tmp_path)])

    # Assert
    assert code == 0


def test_cli_list_prints_patterns(capsys: pytest.CaptureFixture[str]) -> None:
    """`--list` показывает паттерн и рецепт текущего долга."""
    # Act
    code = policy.main(['--list'])

    # Assert
    assert code == 0
    output = capsys.readouterr().out
    assert 'component-sections' in output
    assert 'state-facade' in output
