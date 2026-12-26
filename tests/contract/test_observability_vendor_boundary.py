"""Граница vendor-neutral ядра трейсинга: SDK и vendor-имена не проникают в engine."""

from __future__ import annotations

import ast
import re
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_TRACING = _ROOT / 'src' / 'agent_core' / 'agent_tracing'
_ENGINE_FILES = (
    'tracing.py',
    'lifecycle.py',
    'masking.py',
    'context.py',
    'policy.py',
    'errors.py',
    'collector.py',
    'ca.py',
    'provider_bridge.py',
)
_VENDOR_ROOTS = frozenset({'phoenix', 'langfuse', 'mlflow', 'opik'})
_FORBIDDEN_ENGINE_IMPORTS = (
    'src.infrastructure.observability',
    'src.infrastructure.config.observability',
    'src.agent_core.agent_tracing.settings',
)
_VENDOR_ENV = re.compile(r'PHOENIX_|LANGFUSE_|MLFLOW_|OPIK_')


def _imports(path: Path) -> list[str]:
    """Вернуть все импортируемые модули файла, включая ленивые импорты."""
    tree = ast.parse(path.read_text(encoding='utf-8'))
    modules: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.append(node.module)
    return modules


def test_core_engine_does_not_import_vendor_sdk_or_configs() -> None:
    """Engine-модули не импортируют vendor SDK, их конфиги и adapters-пакеты."""
    offenders: list[str] = []
    for name in _ENGINE_FILES:
        path = _TRACING / name
        for module in _imports(path):
            root = module.split('.')[0]
            if root in _VENDOR_ROOTS or any(
                module == prefix or module.startswith(f'{prefix}.') for prefix in _FORBIDDEN_ENGINE_IMPORTS
            ):
                offenders.append(f'{name}: {module}')
    assert not offenders, f'Ядро трейсинга импортирует vendor/adapters: {sorted(offenders)}'


def test_core_engine_has_no_vendor_env_names() -> None:
    """Engine-модули не содержат backend-specific env-имён даже в комментариях."""
    offenders: list[str] = []
    for name in _ENGINE_FILES:
        source = (_TRACING / name).read_text(encoding='utf-8')
        found = sorted(set(_VENDOR_ENV.findall(source)))
        if found:
            offenders.append(f'{name}: {found}')
    assert not offenders, f'Vendor env-имена в ядре: {offenders}'


def test_agent_tracing_package_never_imports_vendor_sdks() -> None:
    """Ни один модуль пакета трейсинга не импортирует vendor SDK напрямую."""
    offenders: list[str] = []
    for path in sorted(_TRACING.rglob('*.py')):
        if '__pycache__' in path.parts:
            continue
        for module in _imports(path):
            if module.split('.')[0] in _VENDOR_ROOTS:
                offenders.append(f'{path.name}: {module}')
    assert not offenders, f'Прямые vendor SDK импорты в agent_tracing: {sorted(offenders)}'


def test_prompt_registry_is_decoupled_from_phoenix_config() -> None:
    """Prompt registry читает политику контента из нейтрального ядра, не из Phoenix-конфига."""
    modules = _imports(_ROOT / 'src' / 'agent_core' / 'prompts' / 'registry.py')
    assert not any(module == 'src.agent_core.agent_tracing.settings' for module in modules)
    assert not any(module.split('.')[0] in _VENDOR_ROOTS for module in modules)


def test_observability_config_is_the_neutral_owner_of_vendor_sections() -> None:
    """Vendor-секции и совместимый Phoenix-конфиг живут в infrastructure.config."""
    source = (_ROOT / 'src' / 'infrastructure' / 'config' / 'observability.py').read_text(encoding='utf-8')
    for name in ('LangfuseSection', 'MLflowSection', 'OpikSection', 'PhoenixSection', 'ObservabilityConfig'):
        assert f'class {name}' in source
    assert 'PHOENIX_PROJECT' in source
    assert "env_prefix='OBSERVABILITY_'" in source
    assert "env_name_prefix: ClassVar[str] = 'OBSERVABILITY_LANGFUSE__'" in source
    assert "env_name_prefix: ClassVar[str] = 'OBSERVABILITY_MLFLOW__'" in source
    assert "env_name_prefix: ClassVar[str] = 'OBSERVABILITY_OPIK__'" in source
