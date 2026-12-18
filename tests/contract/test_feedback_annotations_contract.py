"""Границы слоя для аннотаций оценок: application не знает Phoenix/agent_core."""

from __future__ import annotations

import ast
from pathlib import Path

_FORBIDDEN_PREFIXES = ('httpx', 'phoenix', 'opentelemetry', 'src.agent_core', 'src.infrastructure')
_FEEDBACK_FILES = (
    Path('src/application/conversations/feedback.py'),
    Path('src/application/conversations/ports.py'),
)
_REQUIRED_FILES = (
    Path('src/agent_core/agent_tracing/context.py'),
    Path('src/agent_core/agent_tracing/settings.py'),
    Path('src/infrastructure/observability/phoenix_annotations.py'),
    Path('src/bootstrap/factories/assembly.py'),
)


def _imported_modules(source: str) -> set[str]:
    modules: set[str] = set()
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            modules.add(node.module)
    return modules


def test_feedback_application_files_do_not_import_external_adapters() -> None:
    """Use case и порты не импортируют httpx, Phoenix, OTel, agent_core или infrastructure."""
    offenders: list[str] = []
    for path in _FEEDBACK_FILES:
        source = path.read_text(encoding='utf-8')
        for module in sorted(_imported_modules(source)):
            if any(module == prefix or module.startswith(f'{prefix}.') for prefix in _FORBIDDEN_PREFIXES):
                offenders.append(f'{path}: {module}')

    assert not offenders, f'Application нарушает границу: {offenders}'


def test_feedback_annotation_integration_files_exist() -> None:
    """Точки вертикального среза присутствуют в owned-модулях."""
    missing = [path.as_posix() for path in _REQUIRED_FILES if not path.is_file()]

    assert not missing, f'Нет файлов вертикального среза: {missing}'


def test_trace_id_not_exposed_in_public_run_dto() -> None:
    """`serialize_run` не включает внутренний trace_id."""
    from src.application.runs.dto import RunRecord  # noqa: PLC0415 - проверка allowlist DTO
    from src.ui_reflex.api.dto import serialize_run  # noqa: PLC0415 - проверка allowlist DTO

    record = RunRecord(
        run_id='run-1',
        conversation_id='conv-1',
        thread_id='conv-1',
        user_id='usr-1',
        agent_id='agent',
        trace_id='a' * 32,
    )

    assert 'trace_id' not in serialize_run(record)
