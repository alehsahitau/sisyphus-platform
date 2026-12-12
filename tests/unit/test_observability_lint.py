"""Тесты политики наблюдаемости: L1 (FATAL) и L2 (молчаливый `except`).

Проверяется поведение сканера на синтетических файлах, а не текст скрипта:
изменение правила (allowlist, `noqa`, набор «тихих» вызовов) должно менять
результат. Корень репозитория подменяется на `tmp_path`, поэтому путь файла
остаётся относимым к allowlist тем же способом, что и в рабочем дереве.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from scripts.quality import observability_lint as lint

if TYPE_CHECKING:
    from pathlib import Path

    import pytest


def _scan(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
    *,
    rel: str = 'src/app.py',
) -> list[lint.Finding]:
    """Записать `source` по пути `rel` в подменённом корне и прогнать сканер."""
    monkeypatch.setattr(lint, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(lint, 'SRC_ROOT', tmp_path / 'src')
    path = tmp_path / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding='utf-8')
    return lint.scan([tmp_path])


def _rules(findings: list[lint.Finding]) -> list[str]:
    """Правила найденных замечаний в порядке обхода."""
    return [item.rule for item in findings]


def test_l1_fatal_outside_allowlist_is_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`FATAL` вне разрешённого файла валит гейт."""
    findings = _scan(tmp_path, monkeypatch, 'log.fatal("нет")\n')

    assert _rules(findings) == ['L1']
    assert findings[0].error is True


def test_l1_fatal_in_allowlist_path_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Разрешённый файл может использовать `FATAL`."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'log.fatal("нет")\n',
        rel='src/infrastructure/logging/logger.py',
    )

    assert findings == []


def test_l1_fatal_with_noqa_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Явный `noqa` снимает L1: отказ осознанный."""
    findings = _scan(tmp_path, monkeypatch, 'log.fatal("нет")  # noqa: S110 - стенд не стартует\n')

    assert findings == []


def test_l2_except_without_log_or_raise_is_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`except`, который сообщает только пользователю, — предупреждение, не ошибка."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError as exc:\n    self._fail(exc)\n',
    )

    assert _rules(findings) == ['L2']
    assert findings[0].error is False


def test_l2_except_with_user_notice_only_is_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`notice(...)` тоже не оставляет следа для эксплуатации."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError:\n    notice("не вышло")\n',
    )

    assert _rules(findings) == ['L2']


def test_l2_except_with_logger_call_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Вызов логгера закрывает требование следа."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError as exc:\n    _log.warning("сбой", extra={"error_type": type(exc).__name__})\n',
    )

    assert findings == []


def test_l2_except_with_raise_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Проброс ошибки — тоже след, лог не обязателен."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError as exc:\n    raise RuntimeError("сбой") from exc\n',
    )

    assert findings == []


def test_l2_except_with_noqa_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`noqa` с причиной — единственный допустимый способ промолчать."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError:  # noqa: S110 - отказ не влияет на сценарий\n    pass\n',
    )

    assert findings == []


def test_l2_bare_except_pass_is_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Голый `except: pass` теряет причину инцидента."""
    findings = _scan(tmp_path, monkeypatch, 'try:\n    run()\nexcept:\n    pass\n')

    assert _rules(findings) == ['L2']


def test_l2_known_gap_cleanup_call_is_not_reported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Известная недоработка L2: `cleanup()` не входит в «тихие» вызовы.

    Обработчик `except: self._fail(exc); cleanup()` не пишет лог и не пробрасывает
    ошибку, но второй вызов уже не из allowlist `SILENT_CALLS`, поэтому находки
    нет. Тест закрепляет фактическое поведение: исправление линтера обязано
    изменить этот результат и обновить тест вместе с правилом.
    """
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError as exc:\n    self._fail(exc)\n    cleanup()\n',
    )

    assert findings == []


def test_main_fails_on_l1_and_passes_on_l2_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Код возврата: L1 — 1, только L2 — 0."""
    monkeypatch.setattr(lint, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(lint, 'SRC_ROOT', tmp_path / 'src')
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'warning_only.py').write_text(
        'try:\n    run()\nexcept ValueError:\n    self._fail(exc)\n',
        encoding='utf-8',
    )

    assert lint.main([str(tmp_path / 'src')]) == 0
    capsys.readouterr()
    (tmp_path / 'src' / 'fatal.py').write_text('log.fatal("нет")\n', encoding='utf-8')

    assert lint.main([str(tmp_path / 'src')]) == 1
    assert '[L1]' in capsys.readouterr().out


def test_main_reports_missing_path(tmp_path: Path) -> None:
    """Несуществующий путь — ошибка вызова (2), а не «чисто»."""
    assert lint.main([str(tmp_path / 'absent')]) == 2
