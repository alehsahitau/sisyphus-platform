"""Тесты политики наблюдаемости: L1 (FATAL), L2 (молчаливый `except`) и L3.

Проверяется поведение сканера на синтетических файлах, а не текст скрипта:
изменение правила (allowlist, `noqa`, набор «тихих» вызовов, импортированные
алиасы, контрольный поток, `suppress`) должно менять результат. Корень
репозитория подменяется на `tmp_path`, поэтому путь файла остаётся относимым к
allowlist тем же способом, что и в рабочем дереве.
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
    extra_files: dict[str, str] | None = None,
) -> list[lint.Finding]:
    """Записать `source` по пути `rel` в подменённом корне и прогнать сканер."""
    monkeypatch.setattr(lint, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(lint, 'SRC_ROOT', tmp_path / 'src')
    for extra_rel, extra_source in (extra_files or {}).items():
        extra_path = tmp_path / extra_rel
        extra_path.parent.mkdir(parents=True, exist_ok=True)
        extra_path.write_text(extra_source, encoding='utf-8')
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


def test_l2_except_with_user_notice_and_cleanup_is_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`cleanup()` после уведомления не делает обработчик логирующим.

    Обработчик без логгера, `raise` и `noqa` теряет причину инцидента, даже
    если в теле есть вызовы очистки или уведомления пользователя.
    """
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept ValueError as exc:\n    self._fail(exc)\n    cleanup()\n',
    )

    assert _rules(findings) == ['L2']
    assert findings[0].error is False


def test_l2_imported_logging_alias_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Импортированный алиас функции, которая сама логирует, — не молчаливый `except`."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'from src.tools.envelope import fail_envelope as _fail\n\n'
        'def run() -> str:\n'
        '    try:\n'
        '        work()\n'
        '    except ValueError as exc:\n'
        '        return _fail(exc.code)\n'
        '    return "ok"\n',
        extra_files={
            'src/tools/envelope.py': (
                'def fail_envelope(code: str) -> str:\n'
                '    _log.warning("отказ", extra={"code": code})\n'
                '    return code\n'
            )
        },
    )

    assert findings == []


def test_l2_imported_helper_that_logs_only_on_except_stays_warning(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Helper, логирующий лишь при своём сбое, не гарантирует след исходной ошибки."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'from src.tools.status import read_status as status\n\n'
        'def run() -> None:\n'
        '    try:\n'
        '        work()\n'
        '    except BusyError:\n'
        '        status()\n',
        extra_files={
            'src/tools/status.py': (
                'def read_status() -> None:\n'
                '    try:\n'
                '        query()\n'
                '    except ValueError as exc:\n'
                '        _log.warning("сбой", extra={"error_type": type(exc).__name__})\n'
            )
        },
    )

    assert _rules(findings) == ['L2']


def test_l2_local_logging_helper_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Локальный helper, который на каждом пути пишет лог, не считается молчаливым."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'def _log_failure(exc: Exception) -> None:\n'
        '    if isinstance(exc, ValueError):\n'
        '        _log.error("сбой", extra={"error_type": type(exc).__name__})\n'
        '        return\n'
        '    _log.warning("отказ", extra={"error_type": type(exc).__name__})\n\n'
        'def run() -> None:\n'
        '    try:\n'
        '        work()\n'
        '    except ValueError as exc:\n'
        '        _log_failure(exc)\n',
    )

    assert findings == []


def test_l3_control_flow_handler_is_warning_not_l2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Обработчик только контрольного потока виден как L3, а не L2."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'import asyncio\n'
        'async def run() -> None:\n'
        '    try:\n'
        '        await work()\n'
        '    except asyncio.CancelledError:\n'
        '        raise\n'
        '    async for item in items:\n'
        '        try:\n'
        '            await work(item)\n'
        '        except TimeoutError:\n'
        '            continue\n',
    )

    assert _rules(findings) == ['L3', 'L3']
    assert all(item.error is False for item in findings)


def test_l3_control_flow_with_real_error_stays_l2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Смешанный набор с реальной ошибкой не маскируется под контрольный поток."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept (TimeoutError, OSError) as exc:\n    return f"{type(exc).__name__}"\n',
    )

    assert _rules(findings) == ['L2']


def test_l3_control_flow_with_log_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Залогированный таймаут не требует отдельного предупреждения."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'try:\n    run()\nexcept TimeoutError as exc:\n    _log.warning("таймаут", extra={"error_type": type(exc).__name__})\n',
    )

    assert findings == []


def test_l3_contextlib_suppress_is_warning(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`contextlib.suppress` без `noqa` — предупреждение L3, не ошибка."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'import contextlib\ndef run() -> None:\n    with contextlib.suppress(Exception):\n        work()\n',
    )

    assert _rules(findings) == ['L3']
    assert findings[0].error is False


def test_l3_imported_suppress_with_noqa_is_allowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Импортированный `suppress` с `noqa` и причиной снимает L3."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'from contextlib import suppress as quiet\n'
        'def run() -> None:\n'
        '    with quiet(Exception):  # noqa: S110 - очистка не влияет на сценарий\n'
        '        work()\n',
    )

    assert findings == []


def test_main_fails_on_l1_and_passes_on_l2_l3_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Код возврата: L1 — 1, только L2/L3 — 0."""
    monkeypatch.setattr(lint, 'REPO_ROOT', tmp_path)
    monkeypatch.setattr(lint, 'SRC_ROOT', tmp_path / 'src')
    (tmp_path / 'src').mkdir()
    (tmp_path / 'src' / 'warning_only.py').write_text(
        'try:\n    run()\nexcept ValueError:\n    self._fail(exc)\n',
        encoding='utf-8',
    )
    (tmp_path / 'src' / 'control_flow.py').write_text(
        'try:\n    run()\nexcept TimeoutError:\n    return\n',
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


def test_l1_fatal_detected_for_log_method_with_fatal_level(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`.log(FATAL, ...)`, `logging.log(logging.FATAL, ...)` и `.log(50, ...)` — тоже L1."""
    cases = (
        '_log.log(FATAL, "нет")\n',
        'import logging\nlogging.log(logging.FATAL, "нет")\n',
        'ContextLogger.log(50, "нет")\n',
        'self.logger.log(level=logging.FATAL, msg="нет")\n',
    )
    for source in cases:
        findings = _scan(tmp_path, monkeypatch, source)

        assert _rules(findings) == ['L1'], source
        assert findings[0].error is True


def test_l1_fatal_log_in_logger_allowlist_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Legacy-вызов `.log(FATAL, ...)` в самом логгере разрешён allowlist'ом."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'from logging import FATAL\nself.log(FATAL, "нет")\n',
        rel='src/infrastructure/logging/logger.py',
    )

    assert findings == []


def test_l1_non_fatal_log_method_is_not_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """`.log(logging.WARNING, ...)` — обычная запись, не L1."""
    findings = _scan(
        tmp_path,
        monkeypatch,
        'import logging\n_log.log(logging.WARNING, "предупреждение")\n',
    )

    assert _rules(findings) == []
