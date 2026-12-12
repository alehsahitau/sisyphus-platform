"""Окружение не должно протекать секретами, а команды — идти через shell."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from sisyphus_devtools import environment
from sisyphus_devtools.environment import clean_env, database_dsn, run


def test_clean_env_drops_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DATABASE_URL', 'postgresql://user:pass@localhost/db')
    monkeypatch.setenv('OPENAI_API_KEY', 'sk-secret')
    monkeypatch.setenv('SISYPHUS_CORS_ALLOWED_ORIGINS', 'http://localhost:8913')
    env = clean_env()
    assert 'DATABASE_URL' not in env
    assert 'OPENAI_API_KEY' not in env
    assert 'SISYPHUS_CORS_ALLOWED_ORIGINS' not in env
    assert env['PYTHONIOENCODING'] == 'utf-8'


def test_run_uses_argument_list_without_shell(tmp_path: Path) -> None:
    script = tmp_path / 'echo_args.py'
    script.write_text('import sys; print(sys.argv[1:])', encoding='utf-8')
    outcome = run([sys.executable, str(script), '--flag', 'value'], cwd=tmp_path, timeout=30)
    assert outcome.returncode == 0
    assert "'--flag', 'value'" in outcome.stdout


def test_run_times_out(tmp_path: Path) -> None:
    script = tmp_path / 'sleep.py'
    script.write_text('import time; time.sleep(5)', encoding='utf-8')
    outcome = run([sys.executable, str(script)], cwd=tmp_path, timeout=0.3)
    assert outcome.timed_out is True
    assert outcome.returncode == 124


def test_dsn_normalizes_driver(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv('DATABASE_URL', 'postgresql+psycopg://user@localhost/db')
    assert database_dsn() == 'postgresql://user@localhost/db'


def test_dotenv_reads_only_requested_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / '.env').write_text('DATABASE_URL=postgresql://u@h/d\nSECRET=1\n', encoding='utf-8')
    monkeypatch.setattr(environment, 'repo_root', lambda: tmp_path)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    assert environment.read_dotenv_value('DATABASE_URL') == 'postgresql://u@h/d'
    assert environment.read_dotenv_value('SECRET') is None


def test_dotenv_prefers_stand_file_over_legacy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Файл стенда сильнее legacy-корневого `.env`: диагностика видит ту же БД."""
    (tmp_path / 'environment').mkdir()
    (tmp_path / 'environment' / '.env.local').write_text('DATABASE_URL=postgresql://stand/db\n', encoding='utf-8')
    (tmp_path / '.env').write_text('DATABASE_URL=postgresql://legacy/db\n', encoding='utf-8')
    monkeypatch.setattr(environment, 'repo_root', lambda: tmp_path)
    monkeypatch.delenv('DATABASE_URL', raising=False)
    monkeypatch.delenv('APP_ENV', raising=False)

    assert environment.read_dotenv_value('DATABASE_URL') == 'postgresql://stand/db'


def test_resource_dir_prefers_repo_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """В исходниках config/clients лежат в корне проекта."""
    agent = tmp_path / 'agent'
    package = agent / 'src' / 'sisyphus_devtools'
    package.mkdir(parents=True)
    (agent / 'config').mkdir()
    monkeypatch.setattr(environment, '__file__', str(package / 'environment.py'))

    assert environment.resource_dir('config') == agent / 'config'


def test_resource_dir_falls_back_to_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """В wheel config/clients упакованы внутрь пакета."""
    package = tmp_path / 'site-packages' / 'sisyphus_devtools'
    (package / 'config').mkdir(parents=True)
    monkeypatch.setattr(environment, '__file__', str(package / 'environment.py'))

    assert environment.resource_dir('config') == package / 'config'
