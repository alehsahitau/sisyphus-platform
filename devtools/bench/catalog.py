"""Реестр доступных benchmark-источников и их статусов."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ['BENCHMARKS', 'BENCHMARK_ORDER', 'BenchmarkSpec', 'source_specs']

#: Официальный Hermes Bench Nous не имеет публичного набора задач; запись
#: остаётся blocked, чтобы UI не подменял его другим датасетом.
HERMES_BENCH_BLOCKED_REASON = (
    'Официальный набор Nous Research Hermes Bench (150 задач) не опубликован для скачивания: '
    'портал показывает только лидерборд. Публичный riceharvest/hermesbench — другой набор '
    'и не используется как замена.'
)


@dataclass(frozen=True, slots=True)
class BenchmarkSpec:
    """Описание источника бенчмарка.

    Attributes:
        id: Стабильный идентификатор в каталоге.
        title: Человекочитаемое имя.
        version: Закреплённая версия/тег/ревизия.
        license: Лицензия набора.
        source_url: Официальный URL загрузки/каталога.
        homepage: Страница проекта.
        description: Краткое назначение.
        status: `available` или `blocked`.
        reason: Причина недоступности для `blocked`.
        expected_task_count: Ожидаемое число задач, если известно.
    """

    id: str
    title: str
    version: str
    license: str
    source_url: str
    homepage: str
    description: str
    status: str = 'available'
    reason: str = ''
    expected_task_count: int | None = None


#: GAIA2 CLI dataset pinned at the dataset commit that ships 5×160 scenarios.
GAIA2_REVISION = '240ac47bfc62b24c934f95d014ffa5a3cab8b04c'
GAIA2_DATASET = 'meta-agents-research-environments/gaia2-cli'
GAIA2_CONFIGS: tuple[str, ...] = ('adaptability', 'ambiguity', 'execution', 'search', 'time')
GAIA2_TASKS_PER_CONFIG = 160

PINCHBENCH_REF = 'v2.0.0'
TAU2_REF = 'v2.0.0'

BENCHMARK_ORDER: tuple[str, ...] = ('gaia2', 'pinchbench', 'hermes_bench', 'tau2')

BENCHMARKS: dict[str, BenchmarkSpec] = {
    'gaia2': BenchmarkSpec(
        id='gaia2',
        title='GAIA2 (gaia2-cli)',
        version=f'gaia2-cli@{GAIA2_REVISION}',
        license='CC BY 4.0',
        source_url=f'https://huggingface.co/datasets/{GAIA2_DATASET}',
        homepage='https://github.com/facebookresearch/meta-agents-research-environments',
        description='Meta ARE / GAIA2: 800 асинхронных сценариев в 5 configs (adaptability, ambiguity, execution, search, time).',
        expected_task_count=GAIA2_TASKS_PER_CONFIG * len(GAIA2_CONFIGS),
    ),
    'pinchbench': BenchmarkSpec(
        id='pinchbench',
        title='PinchBench',
        version=PINCHBENCH_REF,
        license='MIT',
        source_url='https://github.com/pinchbench/skill',
        homepage='https://pinchbench.com/',
        description='PinchBench skill: реальные задачи для OpenClaw-агентов с manifest, prompt и graders.',
    ),
    'hermes_bench': BenchmarkSpec(
        id='hermes_bench',
        title='Hermes Bench (Nous Research, official)',
        version='official-2026-10',
        license='MIT',
        source_url='https://portal.nousresearch.com/bench',
        homepage='https://portal.nousresearch.com/bench',
        description='Официальный Hermes Bench Nous Research: 150 задач, 25 категорий, workspace-grading.',
        status='blocked',
        reason=HERMES_BENCH_BLOCKED_REASON,
        expected_task_count=150,
    ),
    'tau2': BenchmarkSpec(
        id='tau2',
        title='τ²-bench (tau2-bench)',
        version=TAU2_REF,
        license='MIT',
        source_url='https://github.com/sierra-research/tau2-bench',
        homepage='https://taubench.com/',
        description='Sierra τ²-bench 2.0: data/tau2 с доменами, политиками, tasks и benchmark manifests.',
    ),
}


def source_specs(ids: tuple[str, ...] | list[str] | None = None) -> tuple[BenchmarkSpec, ...]:
    """Вернуть спецификации источников в каноническом порядке."""
    selected = tuple(ids) if ids else BENCHMARK_ORDER
    unknown = [item for item in selected if item not in BENCHMARKS]
    if unknown:
        raise ValueError(f'неизвестные источники: {", ".join(sorted(unknown))}; доступны: {", ".join(BENCHMARK_ORDER)}')
    return tuple(BENCHMARKS[item] for item in BENCHMARK_ORDER if item in selected)
