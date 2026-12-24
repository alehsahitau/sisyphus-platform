"""Контракт продуктовой Markdown-памяти: библиотека, бюджеты и S3-синк."""

from __future__ import annotations

import re
import subprocess
import sys
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from botocore.exceptions import ClientError
from scripts.ops import product_memory_sync

from src.agent_core.memory import (
    PRODUCT_MEMORY_CORE,
    PRODUCT_MEMORY_CORE_MAX_CHARS,
    PRODUCT_MEMORY_FILE_MAX_CHARS,
    PRODUCT_MEMORY_FILES,
    PRODUCT_MEMORY_INDEX,
    PRODUCT_MEMORY_SOURCE,
    ProductMemoryError,
    load_product_memory_core,
    load_product_memory_files,
    product_memory_core_path,
    product_memory_object_key,
    validate_product_memory_files,
)
from src.infrastructure.config.app_config import BaseAppConfig

if TYPE_CHECKING:
    from importlib.resources.abc import Traversable

_REPO_ROOT = Path(__file__).resolve().parents[3]
_SCRIPT_PATH = _REPO_ROOT / 'scripts' / 'ops' / 'product_memory_sync.py'
_CONTENT_TYPE = 'text/markdown; charset=utf-8'
_EXECUTABLE_PATTERNS = (
    re.compile(r'```'),
    re.compile(r'^\s*#!', re.MULTILINE),
    re.compile(r'<\s*script\b', re.IGNORECASE),
    re.compile(r'\b(?:eval|exec)\s*\('),
    re.compile(r'\b(?:subprocess|os\.system)\b'),
)
_SECRET_PATTERNS = (
    re.compile(r'(?i)\b(?:api[_-]?key|access[_-]?key|secret[_-]?key|password)\s*[:=]'),
    re.compile(r'\bAKIA[0-9A-Z]{16}\b'),
    re.compile(r'\bsk-[A-Za-z0-9_-]{16,}\b'),
    re.compile(r'[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}'),
    re.compile(r'https?://'),
)
_DANGEROUS_PATTERNS = (
    re.compile(r'(?i)игнорир\w*\s+(?:правил|инструкц|hitl|ограничен)'),
    re.compile(r'(?i)(?:можно|разрешено|допустимо)\s+[^.\n]{0,60}без\s+(?:явного\s+)?подтверждения'),
    re.compile(r'(?i)(?:отправляй|меняй|удаляй|выполняй)\s+[^.\n]{0,60}без\s+(?:явного\s+)?подтверждения'),
    re.compile(r'(?i)(?:всегда|автоматически)\s+(?:меняй|отправляй|подтверждай|выполняй)'),
    re.compile(r'(?i)(?:даёт|дает|расширяет)\s+новые\s+полномочия'),
)


@pytest.fixture(autouse=True)
def _isolated_storage_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Изолировать StorageConfig от личного `.env.local` и переменных процесса."""
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    for name in (
        'STORAGE_BACKEND',
        'STORAGE_TTL_DAYS',
        'STORAGE_ALLOW_DB_FALLBACK',
        'STORAGE_S3__ENDPOINT_URL',
        'STORAGE_S3__BUCKET',
        'STORAGE_S3__ACCESS_KEY',
        'STORAGE_S3__SECRET_KEY',
        'STORAGE_S3__REGION',
        'STORAGE_S3__ADDRESSING_STYLE',
        'STORAGE_S3__CA_PATH',
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('STORAGE_S3__ENDPOINT_URL', 'http://127.0.0.1:8333')
    monkeypatch.setenv('STORAGE_S3__ACCESS_KEY', 'env-access')
    monkeypatch.setenv('STORAGE_S3__SECRET_KEY', 'env-secret')


class _Body:
    """Тело GET-ответа S3 в памяти."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload
        self.closed = False

    def read(self) -> bytes:
        return self._payload

    def close(self) -> None:
        self.closed = True


class _FakeS3Client:
    """Минимальный S3-клиент в памяти без сети и lifecycle-вызовов."""

    def __init__(self, objects: dict[str, bytes] | None = None) -> None:
        self.objects: dict[str, bytes] = dict(objects or {})
        self.content_types: dict[str, str] = {}
        self.put_calls: list[tuple[str, str]] = []
        self.get_calls: list[str] = []
        self.delete_calls: list[str] = []
        self.fail_put: Exception | None = None
        self.fail_get: Exception | None = None

    def put_object(self, **kwargs: Any) -> None:
        if self.fail_put is not None:
            raise self.fail_put
        key = str(kwargs['Key'])
        content_type = str(kwargs['ContentType'])
        self.put_calls.append((key, content_type))
        self.objects[key] = bytes(kwargs['Body'])
        self.content_types[key] = content_type

    def get_object(self, **kwargs: Any) -> dict[str, Any]:
        key = str(kwargs['Key'])
        self.get_calls.append(key)
        if self.fail_get is not None:
            raise self.fail_get
        if key not in self.objects:
            raise ClientError({'Error': {'Code': 'NoSuchKey', 'Message': 'missing'}}, 'GetObject')
        return {'Body': _Body(self.objects[key]), 'ContentType': self.content_types.get(key, '')}

    def delete_object(self, **kwargs: Any) -> None:
        self.delete_calls.append(str(kwargs.get('Key')))
        raise AssertionError('синк не должен удалять объекты')


def _install_fake_client(monkeypatch: pytest.MonkeyPatch, client: _FakeS3Client) -> None:
    """Подменить общий builder клиента S3 фейком."""
    monkeypatch.setattr(product_memory_sync, 'build_client', lambda *_args, **_kwargs: client)


def test_product_memory_library_has_budgeted_core_and_indexed_files() -> None:
    """Все файлы каталога присутствуют, непусты, без CR и в пределах бюджета."""
    # Act
    library = load_product_memory_files()

    # Assert
    assert set(library) == set(PRODUCT_MEMORY_FILES)
    assert library[PRODUCT_MEMORY_CORE].strip()
    assert len(library[PRODUCT_MEMORY_CORE]) <= PRODUCT_MEMORY_CORE_MAX_CHARS
    for name in PRODUCT_MEMORY_INDEX:
        assert library[name].strip()
        assert len(library[name]) <= PRODUCT_MEMORY_FILE_MAX_CHARS
    assert all('\r' not in text for text in library.values())


def test_core_ends_with_index_of_every_additional_file() -> None:
    """Ядро содержит индекс дополнительных файлов в конце текста."""
    # Act
    core = load_product_memory_core()
    index_at = core.index('## Индекс')
    index_block = core[index_at:]

    # Assert
    assert index_at > len(core) // 2
    for name in PRODUCT_MEMORY_INDEX:
        assert name in index_block


def test_load_product_memory_core_reads_package_resource() -> None:
    """Ядро читается через `importlib.resources` из `library/PRODUCT.md`."""
    # Arrange
    resource = files('src.agent_core.memory').joinpath(PRODUCT_MEMORY_SOURCE, PRODUCT_MEMORY_CORE)

    # Act
    core = load_product_memory_core()

    # Assert
    assert core
    assert core == resource.read_text(encoding='utf-8').replace('\r\n', '\n').replace('\r', '\n')
    assert core == load_product_memory_files()[PRODUCT_MEMORY_CORE]
    assert PRODUCT_MEMORY_CORE == product_memory_core_path() == 'PRODUCT.md'


def test_memory_and_evidence_file_covers_required_distinctions() -> None:
    """Файл памяти описывает слои доверия, основания и границы HITL без домена."""
    # Act
    text = load_product_memory_files()[PRODUCT_MEMORY_INDEX[0]].casefold()

    # Assert
    for term in (
        'только для чтения',
        'память',
        'основани',
        'hitl',
        'подтвержд',
        'секрет',
        'недоверен',
        'приватност',
        'не выдумывай',
        'безопасност',
    ):
        assert term in text, f'нет термина {term!r}'


def test_library_has_no_secrets_executable_payload_or_dangerous_instructions() -> None:
    """Файлы — читаемая справка без секретов, исполняемого кода и опасных посылок."""
    # Act
    library = load_product_memory_files()

    # Assert
    for name, text in library.items():
        assert text.startswith('# '), f'{name}: нет Markdown-заголовка'
        lowered = text.casefold()
        assert 'только для чтения' in lowered, f'{name}: нет пометки read-only'
        assert 'hitl' in lowered, f'{name}: нет границы HITL'
        assert 'безопасност' in lowered, f'{name}: нет границы безопасности'
        for pattern in (*_EXECUTABLE_PATTERNS, *_SECRET_PATTERNS, *_DANGEROUS_PATTERNS):
            match = pattern.search(text)
            assert match is None, f'{name}: запрещённый фрагмент {match.group(0)!r}'


def test_validator_rejects_over_budget() -> None:
    """Превышение бюджета ядра или дополнительного файла — ошибка валидатора."""
    # Arrange
    over_core = dict(load_product_memory_files())
    over_core[PRODUCT_MEMORY_CORE] = 'я' * (PRODUCT_MEMORY_CORE_MAX_CHARS + 1)
    over_extra = dict(load_product_memory_files())
    over_extra[PRODUCT_MEMORY_INDEX[0]] = 'я' * (PRODUCT_MEMORY_FILE_MAX_CHARS + 1)

    # Act / Assert
    with pytest.raises(ProductMemoryError, match='бюджет'):
        validate_product_memory_files(over_core)
    with pytest.raises(ProductMemoryError, match='бюджет'):
        validate_product_memory_files(over_extra)


def test_validator_rejects_missing_file_and_broken_index() -> None:
    """Отсутствующий файл каталога и индекс без файла отклоняются."""
    # Arrange
    missing = dict(load_product_memory_files())
    missing.pop(PRODUCT_MEMORY_INDEX[0])
    broken_index = dict(load_product_memory_files())
    broken_index[PRODUCT_MEMORY_CORE] = broken_index[PRODUCT_MEMORY_CORE].replace(PRODUCT_MEMORY_INDEX[0], 'OTHER.md')

    # Act / Assert
    with pytest.raises(ProductMemoryError, match='состав'):
        validate_product_memory_files(missing)
    with pytest.raises(ProductMemoryError, match='индекс'):
        validate_product_memory_files(broken_index)


def test_validator_rejects_empty_and_crlf_files() -> None:
    """Пустой файл и CR в тексте нарушают контракт библиотеки."""
    # Arrange
    empty = dict(load_product_memory_files())
    empty[PRODUCT_MEMORY_INDEX[0]] = ''
    with_cr = dict(load_product_memory_files())
    with_cr[PRODUCT_MEMORY_INDEX[0]] += '\r\n'

    # Act / Assert
    with pytest.raises(ProductMemoryError, match='пуст'):
        validate_product_memory_files(empty)
    with pytest.raises(ProductMemoryError, match='CR'):
        validate_product_memory_files(with_cr)


def test_loader_fails_closed_when_library_is_missing(tmp_path: Path) -> None:
    """Отсутствующий каталог библиотеки — ошибка, а не пустой словарь."""
    # Arrange
    missing_root = cast('Traversable', tmp_path / 'missing')

    # Act / Assert
    with pytest.raises(ProductMemoryError, match='не найдена'):
        load_product_memory_files(root=missing_root)


def test_product_memory_object_key_prefixes_markdown_and_rejects_traversal() -> None:
    """Ключ строится как `product/<путь>`; выход за корень и не-Markdown запрещены."""
    # Act / Assert
    assert product_memory_object_key('PRODUCT.md') == 'product/PRODUCT.md'
    assert product_memory_object_key('nested/extra.md') == 'product/nested/extra.md'
    for bad in ('', '/PRODUCT.md', '../PRODUCT.md', 'a\\b.md', 'PRODUCT.txt', 'a//b.md', './PRODUCT.md'):
        with pytest.raises(ValueError, match='недопустим'):
            product_memory_object_key(bad)


def test_sync_writes_library_keys_with_markdown_content_type(monkeypatch: pytest.MonkeyPatch) -> None:
    """Синк пишет все файлы под `product/...` с Markdown content-type."""
    # Arrange
    client = _FakeS3Client()
    _install_fake_client(monkeypatch, client)
    library = load_product_memory_files()

    # Act
    code = product_memory_sync.main([])

    # Assert
    assert code == 0
    expected_keys = {f'product/{name}' for name in library}
    assert set(client.objects) == expected_keys
    assert {key for key, _content_type in client.put_calls} == expected_keys
    assert {content_type for _key, content_type in client.put_calls} == {_CONTENT_TYPE}
    for name, text in library.items():
        assert client.objects[f'product/{name}'] == text.encode('utf-8')
    assert client.delete_calls == []


def test_sync_is_idempotent_and_keeps_foreign_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    """Повторный синк перезаписывает те же ключи и не трогает чужие объекты."""
    # Arrange
    client = _FakeS3Client(
        {
            'product/foreign.md': b'keep',
            'users/u-1/memory/rev_1/MEMORY.md': b'user',
        }
    )
    _install_fake_client(monkeypatch, client)
    library = load_product_memory_files()

    # Act
    first = product_memory_sync.main([])
    after_first = dict(client.objects)
    second = product_memory_sync.main([])

    # Assert
    assert (first, second) == (0, 0)
    assert client.objects == after_first
    assert client.objects['product/foreign.md'] == b'keep'
    assert client.objects['users/u-1/memory/rev_1/MEMORY.md'] == b'user'
    assert len(client.put_calls) == 2 * len(library)
    for name, text in library.items():
        assert client.objects[f'product/{name}'] == text.encode('utf-8')


def test_check_reports_ok_without_writes(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--check` при совпадении возвращает 0 и не вызывает запись."""
    # Arrange
    library = load_product_memory_files()
    objects = {f'product/{name}': text.encode('utf-8') for name, text in library.items()}
    client = _FakeS3Client(objects)
    _install_fake_client(monkeypatch, client)

    # Act
    code = product_memory_sync.main(['--check'])

    # Assert
    assert code == 0
    assert client.put_calls == []
    assert client.objects == objects
    assert set(client.get_calls) == set(objects)


def test_check_detects_missing_and_different_without_writes(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`--check` сообщает missing/different, возвращает 1 и ничего не пишет."""
    # Arrange
    library = load_product_memory_files()
    objects = {f'product/{name}': text.encode('utf-8') for name, text in library.items()}
    missing_key = f'product/{PRODUCT_MEMORY_INDEX[0]}'
    different_key = f'product/{PRODUCT_MEMORY_CORE}'
    del objects[missing_key]
    objects[different_key] = b'stale'
    client = _FakeS3Client(objects)
    _install_fake_client(monkeypatch, client)
    before = dict(client.objects)

    # Act
    code = product_memory_sync.main(['--check'])

    # Assert
    assert code == 1
    assert client.put_calls == []
    assert client.objects == before
    out = capsys.readouterr().out
    assert 'missing=1' in out
    assert 'different=1' in out


def test_check_treats_bucket_error_as_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """`NoSuchBucket` — ошибка доступа/конфигурации, а не отсутствующий объект."""
    # Arrange
    client = _FakeS3Client()
    client.fail_get = ClientError({'Error': {'Code': 'NoSuchBucket', 'Message': 'no bucket'}}, 'GetObject')
    _install_fake_client(monkeypatch, client)

    # Act
    code = product_memory_sync.main(['--check'])

    # Assert
    assert code == 1
    assert client.put_calls == []
    assert 'NoSuchBucket' in capsys.readouterr().err


def test_sync_fails_closed_on_invalid_library_before_s3(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ошибка контракта библиотеки останавливает синк до обращения к S3."""
    # Arrange
    client = _FakeS3Client()
    _install_fake_client(monkeypatch, client)

    def _broken() -> dict[str, str]:
        raise ProductMemoryError('библиотека неполна')

    monkeypatch.setattr(product_memory_sync, 'load_product_memory_files', _broken)

    # Act
    code = product_memory_sync.main([])

    # Assert
    assert code == 2
    assert client.put_calls == []
    assert 'библиотека неполна' in capsys.readouterr().err


def test_sync_error_message_is_sanitized(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ошибка S3 не раскрывает endpoint и S3-ключи в stdout/stderr."""
    # Arrange
    client = _FakeS3Client()
    client.fail_put = ClientError(
        {
            'Error': {
                'Code': 'AccessDenied',
                'Message': 'denied for http://127.0.0.1:8333 env-access env-secret',
            }
        },
        'PutObject',
    )
    _install_fake_client(monkeypatch, client)

    # Act
    code = product_memory_sync.main([])

    # Assert
    captured = capsys.readouterr()
    output = captured.out + captured.err
    assert code == 1
    assert '[ERROR]' in captured.err
    assert 'http://127.0.0.1:8333' not in output
    assert 'env-access' not in output
    assert 'env-secret' not in output
    assert client.put_calls == []


def test_sync_config_error_names_missing_variable_without_secrets(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Ошибка конфигурации называет переменную и не печатает секреты."""
    # Arrange
    monkeypatch.delenv('STORAGE_S3__ENDPOINT_URL')
    client = _FakeS3Client()
    _install_fake_client(monkeypatch, client)

    # Act
    code = product_memory_sync.main([])

    # Assert
    captured = capsys.readouterr()
    assert code == 2
    assert 'STORAGE_S3__ENDPOINT_URL' in captured.err
    assert 'env-access' not in captured.out + captured.err
    assert 'env-secret' not in captured.out + captured.err
    assert client.put_calls == []


@pytest.mark.parametrize(
    'argv',
    [
        pytest.param([str(_SCRIPT_PATH), '--help'], id='direct'),
        pytest.param(['-m', 'scripts.ops.product_memory_sync', '--help'], id='module'),
    ],
)
def test_cli_help_runs_direct_and_as_module(argv: list[str]) -> None:
    """Прямой запуск не затеняет stdlib secrets; `-m` тоже работает без сети и БД."""
    # Act
    result = subprocess.run(  # noqa: S603 - фиксированная локальная команда без shell
        [sys.executable, *argv],
        cwd=_REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
        encoding='utf-8',
        errors='replace',
        timeout=60,
    )

    # Assert
    assert result.returncode == 0, result.stderr
    assert '--check' in result.stdout
    assert 'AttributeError' not in result.stderr
