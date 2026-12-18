"""CLI шифрования секретов: encrypt/decrypt/status, бэкап и границы."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

import pytest
from scripts.ops import secrets as script

from src.infrastructure.config.secrets import APPLICATION_KEY_ENV, decrypt_value

if TYPE_CHECKING:
    from pathlib import Path

_KEY = 'correct horse battery staple'
#: Значение dev-контейнера: его читает compose, поэтому оно не шифруется.
_DEV_DB_VALUE = 'sisyphus_pass'
_SAMPLE = (
    '# Комментарий не трогаем\n'
    'SEARCH_EXA_API_KEY=oc_sk_live\n'
    'POSTGRES_PASSWORD=sisyphus_pass\n'
    'EMPTY=\n'
    'LLM_SERVER_PROVIDER__API_KEY=<placeholder>\n'
)


@pytest.fixture(autouse=True)
def _master_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(APPLICATION_KEY_ENV, _KEY)


def _write(tmp_path: Path, text: str = _SAMPLE, *, newline: str = '\n') -> Path:
    path = tmp_path / '.env.local'
    path.write_text(text.replace('\n', newline), encoding='utf-8', newline='')
    return path


def _values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in path.read_text(encoding='utf-8').splitlines():
        if '=' in line and not line.startswith('#'):
            key, value = line.split('=', 1)
            values[key] = value
    return values


def test_encrypt_replaces_only_secrets(tmp_path: Path) -> None:
    """Шифруются секреты, а пароль compose и заглушки остаются как были."""
    path = _write(tmp_path)

    code = script.main(['encrypt', str(path)])

    values = _values(path)
    assert code == 0
    assert values['SEARCH_EXA_API_KEY'].startswith('enc:')
    assert decrypt_value(values['SEARCH_EXA_API_KEY']) == 'oc_sk_live'
    assert values['POSTGRES_PASSWORD'] == _DEV_DB_VALUE
    assert values['LLM_SERVER_PROVIDER__API_KEY'] == '<placeholder>'
    assert values['EMPTY'] == ''


def test_encrypt_does_not_leave_plaintext_backup(tmp_path: Path) -> None:
    """После успешного шифрования открытые значения не остаются на диске."""
    path = _write(tmp_path)

    script.main(['encrypt', str(path)])

    backups = list(tmp_path.glob('.env.local.bak-*'))
    assert backups == []
    assert 'oc_sk_live' not in path.read_text(encoding='utf-8')


def test_encrypt_removes_plaintext_backup_on_write_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Сбой записи после создания копии не оставляет открытые секреты в `.bak`."""
    path = _write(tmp_path)
    before = path.read_text(encoding='utf-8')

    def _fail_write(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise OSError('disk full')

    monkeypatch.setattr(script, '_write_lines', _fail_write)

    code = script.main(['encrypt', str(path)])

    assert code == script._IO_ERROR
    assert path.read_text(encoding='utf-8') == before
    assert list(tmp_path.glob('.env.local.bak-*')) == []


@pytest.mark.skipif(os.name != 'posix', reason='права POSIX не проверяются на Windows')
def test_decrypt_output_is_private(tmp_path: Path) -> None:
    """Файл `-o` с открытыми секретами создаётся только для владельца (0600)."""
    path = _write(tmp_path)
    script.main(['encrypt', str(path)])
    output = tmp_path / 'plain.env'

    script.main(['decrypt', '-o', str(output), str(path)])

    assert output.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name != 'posix', reason='права POSIX не проверяются на Windows')
def test_decrypt_backup_is_private(tmp_path: Path) -> None:
    """Резервная копия при расшифровке на месте не читается чужими (0600)."""
    path = _write(tmp_path)
    script.main(['encrypt', str(path)])

    script.main(['decrypt', str(path)])

    backups = list(tmp_path.glob('.env.local.bak-*'))
    assert len(backups) == 1
    assert backups[0].stat().st_mode & 0o777 == 0o600


def test_encrypt_preserves_crlf(tmp_path: Path) -> None:
    """Переводы строк файла не нормализуются."""
    path = _write(tmp_path, newline='\r\n')

    script.main(['encrypt', str(path)])

    assert b'\r\n' in path.read_bytes()


def test_status_reports_plaintext_and_fails(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Открытый секрет — ненулевой код и имя ключа без значения."""
    path = _write(tmp_path)

    code = script.main(['status', str(path)])

    out = capsys.readouterr().out
    assert code == script._PLAINTEXT_FOUND
    assert 'SEARCH_EXA_API_KEY: plaintext' in out
    assert 'oc_sk_live' not in out


def test_status_is_clean_after_encryption(tmp_path: Path) -> None:
    """После шифрования статус зелёный."""
    path = _write(tmp_path)
    script.main(['encrypt', str(path)])

    assert script.main(['status', str(path)]) == 0


def test_decrypt_writes_separate_file(tmp_path: Path) -> None:
    """Расшифровка в отдельный файл не трогает исходный шифротекст."""
    path = _write(tmp_path)
    script.main(['encrypt', str(path)])
    output = tmp_path / 'plain.env'

    code = script.main(['decrypt', '-o', str(output), str(path)])

    assert code == 0
    assert _values(output)['SEARCH_EXA_API_KEY'] == 'oc_sk_live'
    assert _values(path)['SEARCH_EXA_API_KEY'].startswith('enc:')


def test_decrypt_in_place_creates_backup(tmp_path: Path) -> None:
    """Расшифровка на месте тоже оставляет копию."""
    path = _write(tmp_path)
    script.main(['encrypt', str(path)])

    assert script.main(['decrypt', str(path)]) == 0

    assert _values(path)['SEARCH_EXA_API_KEY'] == 'oc_sk_live'
    backups = list(tmp_path.glob('.env.local.bak-*'))
    assert len(backups) == 1


def test_missing_key_stops_before_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Без APPLICATION_KEY файл не меняется."""
    path = _write(tmp_path)
    before = path.read_text(encoding='utf-8')
    monkeypatch.delenv(APPLICATION_KEY_ENV)

    code = script.main(['encrypt', str(path)])

    assert code == script._KEY_MISSING
    assert path.read_text(encoding='utf-8') == before


def test_missing_file_is_reported(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Несуществующий файл — понятная ошибка, а не трейсбек."""
    code = script.main(['status', str(tmp_path / 'absent.env')])

    assert code == script._IO_ERROR
    assert 'не найден' in capsys.readouterr().err


def test_script_never_prints_secret_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Ни одна команда не печатает открытое значение."""
    path = _write(tmp_path)
    script.main(['status', str(path)])
    script.main(['encrypt', str(path)])
    script.main(['status', str(path)])

    captured = capsys.readouterr()
    assert 'oc_sk_live' not in captured.out + captured.err


def test_status_lists_encrypted_keys_without_values(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Статус показывает имена и состояние, но не шифротекст."""
    path = _write(tmp_path)
    script.main(['encrypt', str(path)])
    capsys.readouterr()

    script.main(['status', str(path)])

    out = capsys.readouterr().out
    assert 'SEARCH_EXA_API_KEY: encrypted' in out
    assert 'enc:' not in out
    assert os.environ[APPLICATION_KEY_ENV] == _KEY
