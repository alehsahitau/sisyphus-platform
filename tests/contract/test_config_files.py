"""Контракт каталога `config/`: владельцы файлов, оверлеи и отсутствие дублей.

Правило каталога: файл и ключ существуют, только если меняют поведение, несут
данные поставки (тексты, тема UI, каталоги i18n) или задают профильную политику.
Ключ, равный дефолту класса, «замораживает» значение: будущая правка модели
молча не применится, поэтому дубли ловятся тестом, а не глазами.

Тесты читают TOML напрямую (`tomllib`) и не требуют БД и сети: эффективная
конфигурация проверяется отдельной таблицей ожидаемых значений, а не сравнением
с git.
"""

from __future__ import annotations

import os
import re
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from pydantic import BaseModel, SecretStr
from pydantic_core import PydanticUndefined

from src.agent_core.agent_tracing.settings import PhoenixTracingConfig
from src.agent_core.agents.settings import AgentRuntimeConfig
from src.agent_core.harness.settings import HarnessConfig, ProviderHarnessSection, ThinkSection
from src.agent_core.mcp.settings import MCPConfig
from src.agent_core.models.settings import LLMConfig
from src.agent_core.persistence.settings import PersistenceConfig
from src.infrastructure.config.api import ApiSettings
from src.infrastructure.config.app_config import BaseAppConfig, clear_config_cache
from src.infrastructure.config.decision_models import DecisionModelsConfig
from src.infrastructure.config.features import FeatureConfig, FeatureState
from src.infrastructure.config.file_memory import FileMemoryConfig
from src.infrastructure.config.i18n import I18nConfig
from src.infrastructure.config.injection_scanner import InjectionScannerConfig
from src.infrastructure.config.listen_notify import ListenNotifyConfig
from src.infrastructure.config.observability import ObservabilityConfig
from src.infrastructure.config.reflex import ReflexSettings
from src.infrastructure.config.runtime_env import RuntimeEnvConfig
from src.infrastructure.config.screening import ScreeningConfig
from src.infrastructure.config.secrets_vault import SecretsVaultConfig
from src.infrastructure.config.speech import SpeechConfig
from src.infrastructure.config.spend_limits import SpendLimitsConfig
from src.infrastructure.config.storage import StorageConfig
from src.infrastructure.config.subagent_tasks import SubagentTasksConfig
from src.infrastructure.config.support import SupportConfig
from src.infrastructure.config.ui import UiConfig
from src.infrastructure.http.settings import HttpConfig
from src.infrastructure.logging.settings import LoggingConfig
from src.infrastructure.masking.settings import MaskingConfig
from src.infrastructure.sandbox.settings import SandboxConfig
from src.infrastructure.search.settings import SearchConfig

if TYPE_CHECKING:
    from collections.abc import Iterator

_ROOT = Path(__file__).resolve().parents[2]
_CONFIG = _ROOT / 'config'
_DOCS = _ROOT / 'docs' / 'arch' / 'config.md'

#: Профили, для которых каталог поддерживает оверлей `config/<name>.<profile>.toml`.
_PROFILES = ('local', 'test', 'prod')

#: Файлы, которые существуют ради данных поставки, а не ради отличия от дефолта.
_DELIVERY_FILES = {
    'config/ui.toml': 'тема, токены и геометрия shell — продуктовая поставка, а не настройка стенда',
}

#: Файлы, все ключи которых пока равны дефолту. Пусто, когда дублей нет.
_PENDING_DUPLICATES: dict[str, str] = {}

#: Явный безопасный контракт трейсинга: базовый профиль перечисляет значения,
#: совпадающие с безопасными дефолтами класса, чтобы не-prod профили (включая
#: test) не получили debug-настройки; local-debug живёт в `tracing.local.toml`.
_SECURITY_CONTRACT_FILES = {
    'config/tracing.toml': 'явный безопасный контракт трейсинга (capture_content=false, mask_spans=true) '
    'с документацией переменных и оверлеев; значения намеренно совпадают с безопасными дефолтами',
}

#: Точечные исключения для листьев, равных дефолту: `(файл, путь) -> причина`.
#: Дубль листа замораживает значение так же, как дубль файла, поэтому каждое
#: исключение объясняется и проверяется тестами на актуальность.
_LEAF_DEFAULT_EXCEPTIONS: dict[tuple[str, str], str] = {}

#: Классы, которые читают файл вне `APP_CONFIG_DIR` (данные поставки с base_dir).
_SKIPS_TYPO_CHECK = frozenset({I18nConfig})

_CLASSES = (
    AgentRuntimeConfig,
    PhoenixTracingConfig,
    ObservabilityConfig,
    HarnessConfig,
    MCPConfig,
    LLMConfig,
    PersistenceConfig,
    FileMemoryConfig,
    RuntimeEnvConfig,
    FeatureConfig,
    ReflexSettings,
    UiConfig,
    HttpConfig,
    LoggingConfig,
    MaskingConfig,
    SearchConfig,
    DecisionModelsConfig,
    ScreeningConfig,
    SecretsVaultConfig,
    SpeechConfig,
    SpendLimitsConfig,
    SubagentTasksConfig,
    InjectionScannerConfig,
    ListenNotifyConfig,
    StorageConfig,
    I18nConfig,
    SupportConfig,
    ApiSettings,
    SandboxConfig,
)

# `RunExecutionConfig` не `BaseAppConfig`: это `frozen dataclass` на `os.getenv`
# без `config_files` и TOML-оверлеев, поэтому его нет в `_CLASSES`.

#: Классы, которые не загружаются «пустым» профилем без env, и причина.
#: `StorageConfig` в prod осознанно требует S3 и креды: без них старт запрещён.
_PROFILE_ENV: dict[tuple[type[BaseAppConfig], str], dict[str, str]] = {
    (StorageConfig, 'prod'): {
        'STORAGE_BACKEND': 's3',
        'STORAGE_S3__ENDPOINT_URL': 'http://127.0.0.1:8333',
        'STORAGE_S3__ACCESS_KEY': 'test-access',
        'STORAGE_S3__SECRET_KEY': 'test-secret',
    },
}

_FOREIGN_ENV_PREFIXES = (
    'SISYPHUS_',
    'AGENT_',
    'HARNESS_',
    'MCP_',
    'LLM_',
    'PERSISTENCE_',
    'FILE_MEMORY_',
    'INJECTION_SCANNER_',
    'LISTEN_NOTIFY_',
    'FEATURES_',
    'SISYPHUS_UI_',
    'SISYPHUS_REFLEX_',
    'SISYPHUS_I18N_',
    'SISYPHUS_API_',
    'HTTP_',
    'LOG_',
    'MASK_',
    'SEARCH_',
    'PHOENIX_',
    'OBSERVABILITY_',
    'STORAGE_',
    'SCREENING_',
    'SECRETS_VAULT_',
    'DECISION_MODELS_',
    'SUPPORT_',
    'SANDBOX_',
    'SPEND_LIMITS_',
    'SUBAGENT_TASKS_',
    'DATABASE_URL',
    'EXA_API_KEY',
)

# Оверлей, обещанный комментарием: имя файла в тексте `config/*.toml`.
_OVERLAY_HINT = re.compile(r'config/[a-z0-9_]+\.(?:prod|test|local)\.toml')


def _relative(path: Path) -> str:
    """Вернуть путь относительно репозитория в POSIX-виде."""
    return path.relative_to(_ROOT).as_posix()


def _norm(value: Any) -> Any:
    """Привести значение модели и TOML к сравнимому виду.

    `frozenset`/`tuple` в модели и `list` в TOML описывают один и тот же набор;
    без нормализации `retry_statuses` выглядел бы отличием.
    """
    if isinstance(value, SecretStr):
        return value.get_secret_value()
    if isinstance(value, BaseModel):
        return {name: _norm(item) for name, item in value.model_dump().items()}
    if isinstance(value, (list, tuple)):
        return sorted(_norm(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return sorted(_norm(item) for item in value)
    if isinstance(value, dict):
        return {name: _norm(item) for name, item in value.items()}
    return value


def _fingerprint(data: dict[str, Any], model: type[BaseModel]) -> list[tuple[str, Any, Any]]:
    """Сопоставить ключи TOML с дефолтами модели.

    Returns:
        Список `(путь, значение_файла, значение_дефолта)` по листьям дерева;
        для секций рекурсия идёт по модели секции.
    """
    rows: list[tuple[str, Any, Any]] = []
    for key, raw in data.items():
        field = model.model_fields[key]
        default = field.get_default(call_default_factory=True)
        if isinstance(default, BaseModel):
            rows.extend(_fingerprint(raw, type(default)))
            continue
        rows.append((key, _norm(raw), _norm(default)))
    return rows


def _base_name(path: Path) -> str:
    """Вернуть базовое имя файла без профильного суффикса.

    `config/persistence.prod.toml` принадлежит тому же классу, что и
    `config/persistence.toml`; профильный суффикс — это слой поверх базы.
    """
    parts = path.stem.split('.')
    if len(parts) > 1 and parts[-1] in _PROFILES:
        parts = parts[:-1]
    return f'{".".join(parts)}{path.suffix}'


def _owner(path: Path) -> type[BaseAppConfig]:
    """Найти единственный класс-владелец файла (для оверлея — владельца базы)."""
    name = f'config/{_base_name(path)}'
    matches = [cls for cls in _CLASSES if name in {Path(item).as_posix() for item in cls.config_files}]
    assert len(matches) == 1, f'{_relative(path)}: владельцев {len(matches)}'
    return matches[0]


def _flatten(data: dict[str, Any], prefix: str = '') -> dict[str, Any]:
    """Разложить TOML в плоские пути `секция.ключ`."""
    flat: dict[str, Any] = {}
    for key, raw in data.items():
        path = f'{prefix}{key}'
        if isinstance(raw, dict):
            flat.update(_flatten(raw, prefix=f'{path}.'))
            continue
        flat[path] = _norm(raw)
    return flat


def _default_leaf(model: type[BaseModel], path: str) -> Any:
    """Вернуть дефолт модели по плоскому пути; `None`, если дефолта нет."""
    fields = model.model_fields
    parts = path.split('.')
    for index, part in enumerate(parts):
        default = fields[part].get_default(call_default_factory=True)
        if index == len(parts) - 1:
            return None if default is PydanticUndefined else _norm(default)
        fields = type(default).model_fields
    return None


@pytest.fixture(autouse=True)
def _isolated_sources(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Изолировать env, dotenv и кэш конфигов.

    Тесты читают реальный `config/` через `APP_CONFIG_DIR`, но не должны
    зависеть от локального `.env` или переменных процесса.
    """
    for name in list(os.environ):
        if name.startswith(_FOREIGN_ENV_PREFIXES):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('APP_CONFIG_DIR', str(_ROOT))
    monkeypatch.setattr(BaseAppConfig, 'env_files', ())
    clear_config_cache()
    yield
    clear_config_cache()


def _config_files() -> list[Path]:
    """Все верхнеуровневые TOML каталога `config/` (каталоги i18n — данные)."""
    return sorted(_CONFIG.glob('*.toml'))


def test_every_config_file_has_single_owner() -> None:
    """Каждый файл принадлежит ровно одному классу и наоборот."""
    paths = _config_files()

    for path in paths:
        _owner(path)


def test_no_config_file_repeats_only_defaults() -> None:
    """Файл существует, только если меняет хотя бы одно значение или несёт данные."""
    # Arrange: только базовые файлы — оверлеи проверяются отдельным правилом.
    candidates = [
        path
        for path in _config_files()
        if path.stem.split('.')[-1] not in _PROFILES and _relative(path) not in _EXCEPTIONS
    ]

    # Act + Assert: файл, где все листья повторяют дефолт, не нужен.
    offenders = []
    for path in candidates:
        rows = _fingerprint(tomllib.loads(path.read_text(encoding='utf-8')), _owner(path))
        if all(value == default for _, value, default in rows):
            offenders.append(_relative(path))
    assert not offenders, f'файлы только из дефолтов: {offenders}'


def _leaf_duplicate_rows(data: dict[str, Any], model: type[BaseModel], prefix: str = '') -> list[tuple[str, Any]]:
    """Найти листья TOML, значение которых совпадает с дефолтом модели.

    Секции `BaseModel` и словари раскрываются до листьев: одна строка TOML
    замораживает ровно один параметр, поэтому проверка файла целиком
    пропускала бы частичные дубли.
    """
    rows: list[tuple[str, Any]] = []
    for key, raw in data.items():
        field = model.model_fields[key]
        default = field.get_default(call_default_factory=True)
        path = f'{prefix}{key}'
        if isinstance(raw, dict) and isinstance(default, BaseModel):
            rows.extend(_leaf_duplicate_rows(raw, type(default), prefix=f'{path}.'))
            continue
        if isinstance(raw, dict) and isinstance(default, dict):
            defaults = {str(item_key): _norm(item_value) for item_key, item_value in default.items()}
            for item_key, item_value in raw.items():
                string_key = str(item_key)
                if string_key in defaults and _norm(item_value) == defaults[string_key]:
                    rows.append((f'{path}.{string_key}', _norm(item_value)))
            continue
        if _norm(raw) == _norm(default):
            rows.append((path, _norm(raw)))
    return rows


def test_no_config_leaf_repeats_default() -> None:
    """Ни один лист не повторяет дефолт модели вне явного allowlist."""
    offenders: list[str] = []
    for path in _config_files():
        relative = _relative(path)
        if path.stem.split('.')[-1] in _PROFILES or relative in _EXCEPTIONS:
            continue
        data = tomllib.loads(path.read_text(encoding='utf-8'))
        for leaf_path, _value in _leaf_duplicate_rows(data, _owner(path)):
            if (relative, leaf_path) not in _LEAF_DEFAULT_EXCEPTIONS:
                offenders.append(f'{relative}:{leaf_path}')
    assert not offenders, f'листья TOML повторяют дефолты модели: {offenders}'


@pytest.mark.parametrize(('filename', 'leaf_path'), sorted(_LEAF_DEFAULT_EXCEPTIONS))
def test_leaf_default_exception_has_reason(filename: str, leaf_path: str) -> None:
    """Точечное исключение объяснено, а не просто пропущено."""
    assert _LEAF_DEFAULT_EXCEPTIONS[(filename, leaf_path)].strip(), f'{filename}:{leaf_path}'


@pytest.mark.parametrize(('filename', 'leaf_path'), sorted(_LEAF_DEFAULT_EXCEPTIONS))
def test_leaf_default_exception_is_still_a_duplicate(filename: str, leaf_path: str) -> None:
    """Исключение не переживает удаление дубля."""
    path = _ROOT / filename
    assert path.is_file(), filename
    duplicates = {
        leaf for leaf, _value in _leaf_duplicate_rows(tomllib.loads(path.read_text(encoding='utf-8')), _owner(path))
    }
    assert leaf_path in duplicates, f'{filename}:{leaf_path} больше не дубль — удалите исключение'


_EXCEPTIONS = {**_DELIVERY_FILES, **_PENDING_DUPLICATES, **_SECURITY_CONTRACT_FILES}


@pytest.mark.parametrize('name', sorted(_EXCEPTIONS))
def test_exception_has_reason(name: str) -> None:
    """Исключение из правила объяснено, а не просто пропущено."""
    reason = _EXCEPTIONS[name]

    assert reason.strip(), f'{name}: исключение без причины'


@pytest.mark.parametrize('name', sorted(_EXCEPTIONS))
def test_exception_points_to_existing_file(name: str) -> None:
    """Исключение не переживает удаление файла.

    Список исключений должен сокращаться вместе с дублями, иначе правило
    «файл только из дефолтов» тихо перестаёт действовать для нового файла с тем
    же именем.
    """
    assert (_ROOT / name).is_file(), f'{name}: исключение для отсутствующего файла — удалите запись из списка'


def test_every_overlay_changes_policy() -> None:
    """Оверлей обязан менять значение: no-op файл маскирует «политики нет».

    Базой сравнения служит `config/<name>.toml`, а если его нет — дефолт класса:
    оверлей без базы тоже обязан отличаться от умолчаний.
    """
    overlays = [path for path in _config_files() if path.stem.split('.')[-1] in _PROFILES]
    assert overlays, 'ни одного оверлея не найдено'

    for path in overlays:
        cls = _owner(path)
        base = path.with_name(_base_name(path))
        baseline = _flatten(tomllib.loads(base.read_text(encoding='utf-8'))) if base.is_file() else {}
        overlay_values = _flatten(tomllib.loads(path.read_text(encoding='utf-8')))

        for key, value in overlay_values.items():
            expected = baseline[key] if key in baseline else _default_leaf(cls, key)
            assert value != expected, f'{_relative(path)}: ключ {key!r} повторяет базу и дефолт'


def test_every_overlay_is_loaded_in_its_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    """Файл `config/<name>.<profile>.toml` реально попадает в источники профиля."""
    overlays = [
        path for path in _config_files() if len(path.stem.split('.')) > 1 and path.stem.split('.')[-1] in _PROFILES
    ]

    for path in overlays:
        # Arrange: профиль файла и владелец базового имени.
        profile = path.stem.split('.')[-1]
        cls = _owner(path)
        monkeypatch.setenv('APP_ENV', profile)
        clear_config_cache()

        # Act: какие файлы класс реально читает в этом профиле.
        loaded = {_relative(Path(item)) for item in cls._existing_paths(cls.config_files, profile_variants=True)}

        # Assert.
        assert _relative(path) in loaded, f'{_relative(path)} не читается в профиле {profile}'


def test_prod_overlays_are_documented_both_ways() -> None:
    """Документ и каталог не расходятся: ни ложных обещаний, ни забытых файлов."""
    # Arrange.
    documented = set(_OVERLAY_HINT.findall(_DOCS.read_text(encoding='utf-8')))
    existing = {_relative(path) for path in _config_files() if path.stem.split('.')[-1] in _PROFILES}

    # Assert: ни ложных обещаний, ни недокументированных файлов.
    assert existing == documented, f'лишние в доке: {documented - existing}; забыты: {existing - documented}'


def test_no_comments_promise_missing_overlays() -> None:
    """Комментарий не обещает оверлей, которого нет в каталоге."""
    # Arrange: комментарии всех файлов каталога.
    text_by_file = {path: path.read_text(encoding='utf-8') for path in _config_files()}

    # Act: обещания, для которых нет файла.
    missing = [
        f'{_relative(path)} -> {hinted}'
        for path, text in text_by_file.items()
        for hinted in _OVERLAY_HINT.findall(text)
        if not (_ROOT / hinted).is_file()
    ]

    assert not missing, f'обещаны отсутствующие файлы: {missing}'


@pytest.mark.parametrize('cls', _CLASSES, ids=lambda item: item.__name__)
@pytest.mark.parametrize('profile', _PROFILES)
def test_profile_loads(cls: type[BaseAppConfig], profile: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """Профиль загружается целиком: удалённый оверлей не ломает инвариант.

    Регресс «убрали оверлей — prod не стартует» ловится здесь, а не на стенде.
    Класс, которому в профиле нужны обязательные env-значения, получает их из
    `_PROFILE_ENV`: «пустой» запуск не является валидной конфигурацией стенда.
    """
    for name, value in _PROFILE_ENV.get((cls, profile), {}).items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv('APP_ENV', profile)
    clear_config_cache()

    cls.load()


@pytest.mark.parametrize(
    'cls',
    [item for item in _CLASSES if item not in _SKIPS_TYPO_CHECK and item.config_files],
    ids=lambda i: i.__name__,
)
def test_unknown_toml_key_is_rejected(
    cls: type[BaseAppConfig],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Опечатка в верхнеуровневом ключе падает, а не игнорируется молча."""
    # Arrange: реальный файл класса плюс опечатка в верхнеуровневом ключе.
    target = tmp_path / 'config'
    target.mkdir()
    name = Path(cls.config_files[0]).name
    source = _ROOT / 'config' / name
    body = source.read_text(encoding='utf-8') if source.is_file() else ''
    (target / name).write_text(f'unknown_key_typo = 1\n{body}', encoding='utf-8')
    monkeypatch.setenv('APP_CONFIG_DIR', str(tmp_path))
    clear_config_cache()

    # Act + Assert.
    with pytest.raises(ValueError, match='неизвестные ключи'):
        cls.load()


def test_llm_toml_keeps_ollama_as_opt_in_example() -> None:
    """Поставка не задаёт активный провайдер и модель Ollama: это opt-in пример."""
    # Arrange
    data = tomllib.loads((_ROOT / 'config' / 'llm.toml').read_text(encoding='utf-8'))

    # Act + Assert
    assert 'default_provider' not in data
    assert 'ollama' not in data


def test_llm_config_has_empty_ollama_model_by_default() -> None:
    """Класс-дефолт и поставка не подставляют конкретную модель локального сервинга."""
    # Arrange + Act
    config = LLMConfig.load()

    # Assert
    assert config.default_provider == 'ollama'
    assert config.ollama.model == ''


def test_harness_section_has_no_unread_fields() -> None:
    """У `ProviderHarnessSection` нет полей, которые никто не читает.

    Список фиксируется явно: новое поле появляется вместе с местом чтения и
    строкой в этом списке, а не «на будущее».
    """
    assert set(ProviderHarnessSection.model_fields) == {
        'family',
        'tool_call_format',
        'reasoning_mode',
        'supports_tool_calling',
        'strict_json_schema',
        'forbid_react_stopwords',
        'strip_think_tags',
        'preserve_reasoning_content',
        'think_enabled',
        'think_max_calls_per_turn',
        'think_max_thought_chars',
        'excluded_tools',
        'excluded_middleware',
        'base_system_prompt',
        'system_prompt_suffix',
        'tool_description_overrides',
        'prompt_cache_mode',
        'prompt_cache_ttl',
        'prompt_cache_min_tokens',
        'prompt_cache_user_prefix_enabled',
    }


def test_think_section_keeps_only_live_fields() -> None:
    """Глобальные бюджеты `think` не дублируют секционные значения."""
    assert set(ThinkSection.model_fields) == {'enabled', 'ack_message'}


#: Зафиксированные значения, которые обязаны сохраниться после груминга каталога.
#: Таблица читается как контракт: изменил значение — измени строку осознанно.
_EXPECTED_EFFECTIVE: tuple[tuple[type[BaseAppConfig], str, str, Any], ...] = (
    (HttpConfig, 'local', 'verify_ssl', True),
    (HttpConfig, 'prod', 'verify_ssl', True),
    (HttpConfig, 'local', 'limits.max_connections', 100),
    (LoggingConfig, 'local', 'level', ''),
    (LoggingConfig, 'prod', 'mask', True),
    (MaskingConfig, 'local', 'strict', False),
    (MaskingConfig, 'prod', 'key_aware', True),
    (MCPConfig, 'local', 'default_deny', True),
    (MCPConfig, 'prod', 'enabled', False),
    (SearchConfig, 'local', 'enabled', True),
    (SearchConfig, 'prod', 'max_query_chars', 300),
    (ReflexSettings, 'local', 'follower.poll_interval_seconds', 0.4),
    (ReflexSettings, 'prod', 'sharing.enabled', True),
    (PersistenceConfig, 'local', 'auto_setup', True),
    (PersistenceConfig, 'prod', 'auto_setup', False),
    (PhoenixTracingConfig, 'local', 'capture_content', True),
    (PhoenixTracingConfig, 'local', 'mask_spans', False),
    (PhoenixTracingConfig, 'test', 'capture_content', False),
    (PhoenixTracingConfig, 'test', 'mask_spans', True),
    (PhoenixTracingConfig, 'prod', 'capture_content', False),
    (PhoenixTracingConfig, 'prod', 'mask_spans', True),
    (PhoenixTracingConfig, 'prod', 'required', True),
    (AgentRuntimeConfig, 'local', 'capabilities.summarization', True),
    (FeatureConfig, 'local', 'support_assistant', FeatureState.ON),
    (FeatureConfig, 'prod', 'support_assistant', FeatureState.ON),
    (SupportConfig, 'local', 'github.enabled', True),
    (SupportConfig, 'local', 'github.repo', 'alehsahitau/sisyphus'),
    (AgentRuntimeConfig, 'local', 'capabilities.summarization_trigger', 40),
    (AgentRuntimeConfig, 'local', 'capabilities.model_call_limit', 100),
    (AgentRuntimeConfig, 'local', 'capabilities.tool_call_limit', 200),
    (AgentRuntimeConfig, 'local', 'capabilities.loop_guard_threshold', 10),
    (HarnessConfig, 'local', 'ollama.think_max_calls_per_turn', 3),
    (HarnessConfig, 'local', 'ollama.think_max_thought_chars', 1200),
    (HarnessConfig, 'prod', 'mistral.strict_json_schema', True),
    (HarnessConfig, 'prod', 'codestral.supports_tool_calling', False),
    (HarnessConfig, 'prod', 'openai_compatible.family', 'generic'),
    (HarnessConfig, 'prod', 'think.enabled', True),
    (ApiSettings, 'local', 'rate_limit.requests', 1200),
    (SubagentTasksConfig, 'local', 'enabled', False),
    (SubagentTasksConfig, 'local', 'auto_wake', False),
    (SubagentTasksConfig, 'local', 'goal_delegation_enabled', False),
    (SubagentTasksConfig, 'local', 'max_running_subagent_per_user', 2),
    (SubagentTasksConfig, 'local', 'background_worker_slots', 2),
    (SubagentTasksConfig, 'local', 'background_age_boost_after_sec', 120),
)


def _resolve(config: BaseAppConfig, path: str) -> Any:
    """Прочитать вложенное значение по пути `секция.поле`."""
    value: Any = config
    for part in path.split('.'):
        value = getattr(value, part)
    return getattr(value, 'value', value)


@pytest.mark.parametrize(
    ('cls', 'profile', 'path', 'expected'),
    _EXPECTED_EFFECTIVE,
    ids=[f'{cls.__name__}-{profile}-{path}' for cls, profile, path, _ in _EXPECTED_EFFECTIVE],
)
def test_effective_configuration_is_frozen(
    cls: type[BaseAppConfig],
    profile: str,
    path: str,
    expected: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Эффективное значение в профиле совпадает с зафиксированным.

    Это замена сравнению с git: таблица фиксирует намеренное состояние после
    груминга, поэтому удаление файла-дубля требует явного изменения ожидания.
    """
    # Arrange.
    monkeypatch.setenv('APP_ENV', profile)
    clear_config_cache()

    # Act.
    value = _resolve(cls.load(), path)

    # Assert.
    assert value == expected


def test_tracing_base_is_safe_and_local_debug_is_an_overlay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Базовый профиль трейсинга безопасен для test; debug-контент — только local-оверлей."""
    base = tomllib.loads((_ROOT / 'config' / 'tracing.toml').read_text(encoding='utf-8'))
    local = tomllib.loads((_ROOT / 'config' / 'tracing.local.toml').read_text(encoding='utf-8'))
    assert base['capture_content'] is False
    assert base['mask_spans'] is True
    assert local['capture_content'] is True
    assert local['mask_spans'] is False

    monkeypatch.setenv('APP_ENV', 'test')
    clear_config_cache()
    config = PhoenixTracingConfig.load()
    assert config.capture_content is False
    assert config.mask_spans is True


def test_every_config_file_listed_in_docs_table() -> None:
    """Таблица в `docs/arch/config.md` перечисляет все файлы каталога."""
    # Arrange.
    doc = _DOCS.read_text(encoding='utf-8')

    # Act: имена файлов, которых нет в таблице документа.
    missing = [name for name in (_relative(path) for path in _config_files()) if name not in doc]

    assert not missing, f'файлы не упомянуты в документации: {missing}'


_CONFIG_REF = re.compile(r'config/[a-z0-9_]+\.toml')


def test_absent_speech_and_reflex_config_files_are_not_declared() -> None:
    """Классы без TOML не числят отсутствующий файл и не обещают его в docstring/шаблоне."""
    # Arrange: файлы без TOML-поставки должны иметь пустой `config_files`.
    assert SpeechConfig.config_files == ()
    assert ReflexSettings.config_files == ()

    # Act + Assert: ни шаблон, ни docstrings/комментарии этих модулей не ссылаются
    # на несуществующие config/speech.toml и config/reflex.toml.
    sample = (_ROOT / 'environment' / '.env.local.sample').read_text(encoding='utf-8')
    assert 'config/speech.toml' not in sample
    assert 'config/reflex.toml' not in sample
    for relative in (
        'src/infrastructure/config/speech.py',
        'src/infrastructure/config/reflex.py',
        'src/bootstrap/factories/speech.py',
        'src/ui_reflex/chat/follow.py',
        'src/ui_reflex/chat/state.py',
    ):
        text = (_ROOT / relative).read_text(encoding='utf-8')
        assert 'config/speech.toml' not in text, relative
        assert 'config/reflex.toml' not in text, relative


def test_env_sample_references_only_existing_or_explicitly_absent_config_files() -> None:
    """Комментарий шаблона не отправляет к отсутствующему `config/*.toml` без пометки."""
    # Arrange
    sample = (_ROOT / 'environment' / '.env.local.sample').read_text(encoding='utf-8')

    # Act: ссылки на несуществующие файлы допустимы только в явном отрицании.
    offenders: list[str] = []
    for line in sample.splitlines():
        for reference in _CONFIG_REF.findall(line):
            if (_ROOT / reference).is_file():
                continue
            lowered = line.lower()
            if ' нет' not in lowered and 'не нужен' not in lowered and 'отдельного' not in lowered:
                offenders.append(f'{reference}: {line.strip()}')

    # Assert
    assert not offenders, f'шаблон ссылается на отсутствующие конфиги без пояснения: {offenders}'


def test_python_dotenv_is_direct_project_dependency() -> None:
    """`python-dotenv` импортируется напрямую, а не живёт только транзитивно."""
    # Arrange
    data = tomllib.loads((_ROOT / 'pyproject.toml').read_text(encoding='utf-8'))

    # Act
    dependencies = [str(item).replace(' ', '') for item in data['project']['dependencies']]

    # Assert
    assert 'python-dotenv>=1.2.4' in dependencies


def test_logging_and_masking_configs_do_not_claim_missing_toml_files() -> None:
    """`LoggingConfig`/`MaskingConfig` не ищут несуществующие config/*.toml."""
    assert LoggingConfig.config_files == ()
    assert MaskingConfig.config_files == ()
    assert not (_CONFIG / 'logging.toml').exists()
    assert not (_CONFIG / 'masking.toml').exists()
