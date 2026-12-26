"""CLI ротации KEK Secret Vault: конфигурация, dry-run и санитизация ошибок."""

from __future__ import annotations

import base64
from typing import TYPE_CHECKING

import pytest
import scripts.ops.rotate_secrets_kek as rotate_module

if TYPE_CHECKING:
    from typing import Any

_KEY_V1 = 'SISYPHUS_SECRETS_KEK_V1'
_KEY_V2 = 'SISYPHUS_SECRETS_KEK_V2'
_DSN = 'postgresql://user:top-secret-password@db:5432/sisyphus'


def _install_kek_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (_KEY_V1, _KEY_V2, 'SISYPHUS_SECRETS_KEK_ACTIVE'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(_KEY_V1, base64.b64encode(b'a' * 32).decode('ascii'))
    monkeypatch.setenv(_KEY_V2, base64.b64encode(b'b' * 32).decode('ascii'))
    monkeypatch.setattr(rotate_module, 'load_env_file', lambda: ())


def test_rotate_cli_rejects_invalid_kek_without_echoing_value(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Невалидный KEK — ошибка конфигурации; значение ключа не печатается."""
    # Arrange
    _install_kek_env(monkeypatch)
    monkeypatch.setenv(_KEY_V1, 'top-secret-invalid-key-value')

    # Act
    code = rotate_module.main(['--from-version', '1', '--to-version', '2'])
    captured = capsys.readouterr()

    # Assert
    assert code == rotate_module._CONFIG_ERROR
    assert 'top-secret-invalid-key-value' not in captured.err
    assert _KEY_V1 in captured.err


def test_rotate_cli_dry_run_uses_database_url_fallback(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Dry-run берёт fallback DSN, передаёт батч/ключи и не печатает секреты."""
    # Arrange
    _install_kek_env(monkeypatch)
    requested: list[str] = []

    def _resolve(name: str, **kwargs: Any) -> str:
        del kwargs
        requested.append(name)
        return '' if name == rotate_module.DSN_ENV else _DSN

    captured_call: dict[str, Any] = {}

    def _fake_rotate(dsn: str, **kwargs: Any) -> int:
        captured_call['dsn'] = dsn
        captured_call.update(kwargs)
        return 7

    monkeypatch.setattr(rotate_module, 'resolve_env_value', _resolve)
    monkeypatch.setattr(rotate_module, '_rotate', _fake_rotate)

    # Act
    code = rotate_module.main(['--from-version', '1', '--to-version', '2', '--dry-run', '--batch-size', '50'])
    captured = capsys.readouterr()

    # Assert
    assert code == rotate_module._OK
    assert requested == [rotate_module.DSN_ENV, rotate_module.FALLBACK_DSN_ENV]
    assert captured_call['dsn'] == _DSN
    assert captured_call['from_version'] == 1
    assert captured_call['to_version'] == 2
    assert captured_call['batch_size'] == 50
    assert captured_call['dry_run'] is True
    assert captured_call['old_kek'] == b'a' * 32
    assert captured_call['new_kek'] == b'b' * 32
    assert 'dry-run: rows=7 from=1 to=2' in captured.out
    assert _DSN not in captured.out
    assert base64.b64encode(b'a' * 32).decode('ascii') not in captured.out


def test_rotate_cli_sanitizes_dsn_and_password_in_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Сбой БД не печатает DSN и пароль."""
    # Arrange
    _install_kek_env(monkeypatch)
    monkeypatch.setattr(rotate_module, 'resolve_env_value', lambda name, **kwargs: _DSN)

    def _fail_rotate(dsn: str, **kwargs: Any) -> int:
        del kwargs
        raise RuntimeError(f'failed on {dsn}')

    monkeypatch.setattr(rotate_module, '_rotate', _fail_rotate)

    # Act
    code = rotate_module.main(['--from-version', '1', '--to-version', '2'])
    captured = capsys.readouterr()

    # Assert
    assert code == rotate_module._RUNTIME_ERROR
    assert _DSN not in captured.err
    assert 'top-secret-password' not in captured.err
    assert '<dsn>' in captured.err


@pytest.mark.parametrize('argv', [[], ['--from-version', '0'], ['--from-version', '1', '--batch-size', '0']])
def test_rotate_cli_rejects_invalid_arguments(argv: list[str]) -> None:
    """Обязательная положительная версия и размер батча проверяются argparse."""
    with pytest.raises(SystemExit):
        rotate_module._parse_args(argv)
