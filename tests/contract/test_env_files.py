"""Контракт раскладки dotenv-файлов стенда (`environment/`).

Файлы стенда отделены от файлов поставки: локальный шаблон и prod-раскладка
в git, личный `.env.local` — нет. Справочник ключей — объединение двух
отслеживаемых шаблонов. Приоритет проверяется на реальном загрузчике:
процесс сильнее файла, `.env.local` сильнее профиля, профиль сильнее базы.
Тесты не требуют Docker, БД и сети.
"""

from __future__ import annotations

import fnmatch
import logging
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from src.infrastructure.config.env import load_env_files, resolve_env_files
from src.infrastructure.config.secrets import looks_secret

if TYPE_CHECKING:
    from collections.abc import Iterator

_ROOT = Path(__file__).resolve().parents[2]
_ENV_DIR = _ROOT / 'environment'
_CONFIG_DOC = _ROOT / 'docs' / 'arch' / 'config.md'
_DEPLOYMENT_DOC = _ROOT / 'docs' / 'arch' / 'deployment.md'
_README = _ROOT / 'README.md'

#: Ключ dotenv-файла: имя в UPPER_SNAKE, в том числе закомментированное
#: (`# KEY=value`) — шаблон документирует и необязательные ключи.
_KEY_LINE = re.compile(r'^#?\s*([A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)=', re.MULTILINE)

#: Чтение env из кода: `os.getenv('KEY')` / `os.getenv("KEY")`.
_GETENV = re.compile(r"""getenv\(\s*['"]([A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)['"]""")

#: Ключ, упомянутый в документации в обратных кавычках.
_DOC_KEY = re.compile(r'`([A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)`')

#: Отслеживаемые шаблоны стенда: их объединение — справочник ключей.
_TEMPLATES = ('.env.local.sample', '.env.prod')

#: Ключи, которые читаются кодом, но намеренно не входят в шаблоны.
_NOT_IN_TEMPLATES = {
    'BACKUP_DIR': 'каталог копий для shell-скриптов, а не настройка приложения',
    'EXA_API_KEY': 'алиас SEARCH_EXA_API_KEY; в шаблоне описан комментарием',
    'LOADTEST_LATENCY_SEC': 'параметр нагрузочного стенда (compose.loadtest.yml)',
    'SISYPHUS_BACKEND_PORT': 'порт 8913 задаёт rxconfig.py по умолчанию; переопределяется только процессом',
    'SISYPHUS_LAN_HOST': 'адрес LAN-стенда для scripts/dev/lan_run.py',
    'SISYPHUS_UI_REPLICAS': 'число реплик dev-стека (scripts/dev/dev_stack.py)',
    'UI_REPLICAS': 'алиас SISYPHUS_UI_REPLICAS для dev-стека',
}


@pytest.fixture(autouse=True)
def _process_env_snapshot() -> Iterator[None]:
    """Вернуть `os.environ` в исходное состояние: загрузчик пишет в сам процесс."""
    snapshot = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(snapshot)


@pytest.fixture(autouse=True)
def _reset_env_warnings(monkeypatch: pytest.MonkeyPatch) -> None:
    """Сбросить дедупликацию предупреждений: иначе второй тест не увидит WARNING."""
    from src.infrastructure.config import env as env_module  # noqa: PLC0415 - приватный флаг модуля

    monkeypatch.setattr(env_module, '_warned', set())


@pytest.fixture(autouse=True)
def _capture_warnings(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """Собрать предупреждения загрузчика на уровне `WARNING`."""
    with caplog.at_level(logging.WARNING):
        yield


def _keys(path: Path) -> set[str]:
    """Собрать ключи dotenv-файла (включая закомментированные)."""
    return set(_KEY_LINE.findall(path.read_text(encoding='utf-8')))


def _template_keys() -> set[str]:
    """Объединение ключей всех отслеживаемых шаблонов стенда."""
    keys: set[str] = set()
    for name in _TEMPLATES:
        keys |= _keys(_ENV_DIR / name)
    return keys


def _stand(tmp_path: Path, files: dict[str, str]) -> Path:
    """Создать `environment/` с заданными файлами и вернуть корень стенда."""
    directory = tmp_path / 'environment'
    directory.mkdir()
    for name, content in files.items():
        (directory / name).write_text(content, encoding='utf-8')
    return tmp_path


def _ignored(relative: str, *, ignore_file: Path) -> bool:
    """Проверить путь по ignore-файлу без запуска git/docker.

    Последнее совпавшее правило побеждает; правило без `/` сопоставляется с
    любым компонентом пути (как в `.gitignore`).
    """
    ignored = False
    for raw in ignore_file.read_text(encoding='utf-8').splitlines():
        pattern = raw.strip()
        if not pattern or pattern.startswith('#'):
            continue
        negate = pattern.startswith('!')
        if negate:
            pattern = pattern[1:]
        pattern = pattern.rstrip('/')
        matched = fnmatch.fnmatch(relative, pattern) or relative.startswith(f'{pattern}/')
        if not matched and '/' not in pattern:
            matched = any(fnmatch.fnmatch(part, pattern) for part in relative.split('/'))
        if matched:
            ignored = not negate
    return ignored


def _warning_codes(caplog: pytest.LogCaptureFixture) -> set[str]:
    """Коды `WARNING`-событий загрузчика."""
    return {str(record.__dict__.get('code')) for record in caplog.records if record.__dict__.get('code')}


class _Recorder(logging.Handler):
    """Хендлер, складывающий записи в список без форматирования."""

    def __init__(self, sink: list[logging.LogRecord]) -> None:
        super().__init__()
        self._sink = sink

    def emit(self, record: logging.LogRecord) -> None:
        """Сохранить запись для проверки."""
        self._sink.append(record)


def _repo_sources() -> Iterator[Path]:
    """Python-файлы рабочего периметра, читающие env."""
    yield from _ROOT.glob('src/**/*.py')
    yield from _ROOT.glob('scripts/**/*.py')
    yield _ROOT / 'rxconfig.py'


def test_dotenv_layout_is_ignored_except_templates_and_prod() -> None:
    """git хранит шаблоны и prod-раскладку, но не личные файлы стенда."""
    # Arrange: ожидание по каждому файлу схемы.
    expected = {
        'environment/.env.local': True,
        'environment/.env.prod': False,
        'environment/.env.local.sample': False,
        '.env': True,
    }

    # Act
    ignored = {path: _ignored(path, ignore_file=_ROOT / '.gitignore') for path in expected}

    # Assert
    assert ignored == expected


def test_dotenv_priority_local_over_profile_over_base(tmp_path: Path) -> None:
    """Приоритет: `.env.local` > `.env.<profile>` > `.env`."""
    # Arrange
    stand = _stand(
        tmp_path,
        {
            '.env': 'SISYPHUS_LAYER=base\n',
            '.env.test': 'SISYPHUS_LAYER=profile\n',
            '.env.local': 'SISYPHUS_LAYER=local\n',
        },
    )
    os.environ.pop('SISYPHUS_LAYER', None)

    # Act
    loaded = load_env_files(resolve_env_files('test', base_dir=stand))

    # Assert
    assert [path.name for path in loaded] == ['.env', '.env.test', '.env.local']
    assert os.environ['SISYPHUS_LAYER'] == 'local'


def test_process_env_wins_over_dotenv(tmp_path: Path) -> None:
    """Значение из shell/compose сильнее любого файла: файл его не перезаписывает."""
    # Arrange
    stand = _stand(tmp_path, {'.env.local': 'SISYPHUS_LAYER=from-file\n'})
    os.environ['SISYPHUS_LAYER'] = 'from-process'

    # Act
    load_env_files(resolve_env_files('local', base_dir=stand))

    # Assert
    assert os.environ['SISYPHUS_LAYER'] == 'from-process'


def test_local_overlay_is_not_read_in_prod(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """`prod` не читает личный `.env.local` и сообщает об этом."""
    # Arrange
    stand = _stand(
        tmp_path,
        {
            '.env.prod': 'SISYPHUS_LAYER=prod\n',
            '.env.local': 'SISYPHUS_LAYER=local\n',
        },
    )
    os.environ.pop('SISYPHUS_LAYER', None)

    # Act
    paths = resolve_env_files('prod', base_dir=stand)
    load_env_files(paths)

    # Assert
    assert [path.name for path in paths] == ['.env.prod']
    assert os.environ['SISYPHUS_LAYER'] == 'prod'
    assert 'dotenv_local_ignored_in_prod' in _warning_codes(caplog)


def test_profile_is_not_taken_from_dotenv_file(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """`APP_ENV` из файла игнорируется: профиль задаёт только процесс."""
    # Arrange: файл называет себя prod, процесс профиль не задаёт.
    stand = _stand(tmp_path, {'.env.local': 'APP_ENV=prod\nSISYPHUS_LAYER=local\n'})
    os.environ.pop('APP_ENV', None)
    os.environ.pop('SISYPHUS_LAYER', None)

    # Act
    paths = resolve_env_files(base_dir=stand)
    load_env_files(paths)

    # Assert
    assert [path.name for path in paths] == ['.env.local']
    assert 'APP_ENV' not in os.environ
    assert os.environ['SISYPHUS_LAYER'] == 'local'
    assert 'app_env_in_file' in _warning_codes(caplog)


def test_config_source_ignores_profile_from_dotenv_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Второй путь чтения (`BaseAppConfig`) тоже не берёт профиль из файла.

    `env_prefix` наследника превращает ключ в `<PREFIX>_APP_ENV`; такой ключ в
    файле дал бы `is_production=True` при профиле `local`, поэтому источник
    выбрасывает поле профиля и сообщает об этом.
    """
    # Arrange
    import logging  # noqa: PLC0415 - локальный импорт для перехвата события

    from src.agent_core.agent_tracing.settings import PhoenixTracingConfig  # noqa: PLC0415 - локальный импорт
    from src.infrastructure.config.app_config import BaseAppConfig  # noqa: PLC0415 - локальный импорт

    _stand(tmp_path, {'.env.local': 'PHOENIX_APP_ENV=prod\nPHOENIX_PROJECT_NAME=from-file\n'})
    monkeypatch.setattr(BaseAppConfig, 'env_base_dir', tmp_path)
    monkeypatch.delenv('APP_ENV', raising=False)
    monkeypatch.delenv('PHOENIX_PROJECT_NAME', raising=False)
    events: list[logging.LogRecord] = []
    handler = _Recorder(events)
    source = logging.getLogger('src.infrastructure.config.app_config')
    source.addHandler(handler)
    try:
        # Act
        config = PhoenixTracingConfig.load()
    finally:
        source.removeHandler(handler)

    # Assert
    assert config.app_env.value == 'local'
    assert config.project_name == 'from-file'
    warnings = [getattr(record, 'code', None) for record in events if record.levelno >= logging.WARNING]
    assert warnings == ['app_env_in_file']


def test_legacy_root_dotenv_is_read_with_warning(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    """Пока `environment/` пуст, корневой `.env` читается с предупреждением о переезде."""
    # Arrange
    (tmp_path / '.env').write_text('SISYPHUS_LAYER=legacy\n', encoding='utf-8')
    os.environ.pop('SISYPHUS_LAYER', None)

    # Act
    paths = resolve_env_files('local', base_dir=tmp_path)
    load_env_files(paths)

    # Assert
    assert paths == (tmp_path / '.env',)
    assert os.environ['SISYPHUS_LAYER'] == 'legacy'
    assert 'dotenv_legacy_root' in _warning_codes(caplog)


def test_legacy_root_dotenv_is_ignored_when_stand_layout_exists(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Наличие любого файла стенда выключает legacy-путь и подсказывает `make env`."""
    # Arrange: профильного файла для `local` нет, но раскладка уже переехала.
    stand = _stand(tmp_path, {'.env.prod': 'SISYPHUS_LAYER=prod\n'})
    (stand / '.env').write_text('SISYPHUS_LAYER=legacy\n', encoding='utf-8')

    # Act
    paths = resolve_env_files('local', base_dir=stand)

    # Assert
    assert paths == ()
    assert 'dotenv_legacy_root_ignored' in _warning_codes(caplog)


def test_absent_stand_dir_keeps_process_env_only(tmp_path: Path) -> None:
    """Без каталога и legacy-файла загрузчик ничего не читает, но и не падает."""
    # Arrange
    os.environ['SISYPHUS_LAYER'] = 'from-process'

    # Act
    paths = resolve_env_files('local', base_dir=tmp_path)
    loaded = load_env_files(paths)

    # Assert
    assert paths == ()
    assert loaded == ()
    assert os.environ['SISYPHUS_LAYER'] == 'from-process'


def test_docker_context_excludes_stand_dotenv() -> None:
    """Реальные файлы стенда не уезжают в образ, шаблоны и `config/` остаются в контексте."""
    # Arrange
    expected = {
        'environment/.env.local': True,
        'environment/.env.prod': True,
        'environment/.env.local.sample': False,
        'config/ui.toml': False,
    }

    # Act
    ignored = {path: _ignored(path, ignore_file=_ROOT / '.dockerignore') for path in expected}

    # Assert
    assert ignored == expected


def test_dotenv_templates_cover_process_env_readers() -> None:
    """Каждая переменная из кода есть в шаблонах стенда (или в явном allowlist)."""
    # Arrange
    declared = _template_keys()
    used: set[str] = set()
    for path in _repo_sources():
        used |= set(_GETENV.findall(path.read_text(encoding='utf-8', errors='ignore')))

    # Act
    missing = used - declared - set(_NOT_IN_TEMPLATES)

    # Assert
    assert missing == set()


def test_prod_template_declares_no_key_outside_local_reference() -> None:
    """Prod-раскладка не вводит ключей, которых нет в локальном справочнике."""
    # Arrange
    local = _keys(_ENV_DIR / '.env.local.sample')
    prod = _keys(_ENV_DIR / '.env.prod')

    # Act
    undeclared = prod - local

    # Assert
    assert undeclared == set()


def test_dotenv_keys_are_documented_in_config_doc() -> None:
    """Шаблон стенда и `docs/arch/config.md` не расходятся по составу ключей."""
    # Arrange
    declared = _template_keys()
    documented = set(_DOC_KEY.findall(_CONFIG_DOC.read_text(encoding='utf-8')))

    # Act
    undocumented = declared - documented

    # Assert
    assert undocumented == set()


def test_make_targets_use_stand_env_layout() -> None:
    """Make создаёт личный файл из шаблона и передаёт compose `--env-file`."""
    # Arrange
    makefile = (_ROOT / 'Makefile').read_text(encoding='utf-8')

    # Act
    layout = {
        'local_template': '$(ENV_DIR)/.env.local.sample' in makefile,
        'prod_guard': 'git checkout -- $(ENV_PROD)' in makefile,
        # compose получает абсолютный путь: относительный docker.exe резолвит
        # от своего cwd, и env-файл не находится при запуске из WSL-шелла.
        'compose_env_file': '--env-file $(ENV_LOCAL_DOCKER)' in makefile,
    }

    # Assert
    assert layout == {'local_template': True, 'prod_guard': True, 'compose_env_file': True}


def test_docs_describe_stand_env_dir() -> None:
    """Инструкции по запуску упоминают `environment/`, а не корневой `.env`."""
    # Arrange
    documents = {path.name: path.read_text(encoding='utf-8') for path in (_README, _CONFIG_DOC, _DEPLOYMENT_DOC)}

    # Act
    missing = {name: 'environment/' not in text for name, text in documents.items()}

    # Assert
    assert missing == dict.fromkeys(documents, False)


def test_local_template_keeps_ollama_defaults_opt_in() -> None:
    """Локальные LLM-настройки Ollama — закомментированный пример, а не дефолт стенда."""
    # Arrange
    sample = _ENV_DIR / '.env.local.sample'
    text = sample.read_text(encoding='utf-8')
    opt_in_keys = {
        'LLM_DEFAULT_PROVIDER',
        'LLM_OLLAMA__MODEL',
        'LLM_OLLAMA__BASE_URL',
        'LLM_OLLAMA__NUM_CTX',
        'LLM_OLLAMA__KEEP_ALIVE',
        'LLM_OLLAMA__NUM_PREDICT',
        'LLM_OLLAMA__REASONING',
    }

    # Act
    active = set(re.findall(r'^([A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)=', text, re.MULTILINE))

    # Assert
    assert opt_in_keys.isdisjoint(active), f'активные ключи Ollama в шаблоне: {sorted(opt_in_keys & active)}'
    assert opt_in_keys <= _keys(sample)


def test_local_template_keeps_ui_perimeter_on_8913_only() -> None:
    """Шаблон не тянет legacy :3000 и не дублирует дефолтный порт rxconfig."""
    # Arrange
    sample = _ENV_DIR / '.env.local.sample'
    text = sample.read_text(encoding='utf-8')

    # Act
    active = set(re.findall(r'^([A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)=', text, re.MULTILINE))
    keys = _keys(sample)

    # Assert
    assert 'http://localhost:8913,http://127.0.0.1:8913' in text
    assert ':3000' not in text
    assert 'SISYPHUS_BACKEND_PORT' not in keys
    assert 'SISYPHUS_BACKEND_PORT' not in active
    assert 'PERSISTENCE_SCHEMA_NAME' not in keys
    assert 'PERSISTENCE_ALLOW_IN_MEMORY_FALLBACK' not in keys


def test_template_secrets_are_placeholders_or_ciphertext() -> None:
    """В отслеживаемых шаблонах нет открытых секретов.

    Допустимы заглушки `<...>` и `enc:`-шифротекст. Исключение — локальный
    dev-DSN: его пароль совпадает с `POSTGRES_PASSWORD`, который compose читает
    напрямую и который не является секретом стенда.
    """
    # Arrange
    local_dev_dsn = {'DATABASE_URL', 'PERSISTENCE_DSN'}
    offenders: list[str] = []
    for name in _TEMPLATES:
        for line in (_ENV_DIR / name).read_text(encoding='utf-8').splitlines():
            match = re.match(r'^([A-Z][A-Z0-9_]*(?:__[A-Z0-9_]+)*)=(.*)$', line)
            if match is None:
                continue
            key, value = match.group(1), match.group(2).strip()
            if not value or value.startswith('enc:'):
                continue
            if '<' in value and '>' in value:
                continue
            if name == '.env.local.sample' and key in local_dev_dsn:
                continue
            if looks_secret(key):
                offenders.append(f'{name}:{key}')

    # Assert
    assert offenders == []
