"""Сборка screening-слоя: определения задач, валидация HITL-границы и wiring.

Composition root решает, включён ли слой, и передаёт в реестр middleware один
binding. Задача слоя описывает наблюдаемые инструменты, вопросы и порог; сам
слой не хранит продуктовых имён. Screening никогда не решает судьбу
подтверждаемых действий: инструменты с побочным эффектом и `interrupt_on`
в набор наблюдаемых не попадают, сборка отвергает такой конфликт, а
composition root при этом выключает слой.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from src.agent_core.agents.middlewares.tool_screening import ScreeningBinding
from src.application.screening.contracts import BinaryQuestion, ScreeningTaskPolicy
from src.application.screening.service import ScreeningService
from src.infrastructure.screening.fake import FakeScreeningModel
from src.infrastructure.screening.gateway import ScreeningTaskDefinition, ToolScreeningGateway
from src.infrastructure.screening.observer import ScreeningObserver
from src.infrastructure.screening.policy import ScreeningRuntimePolicy

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from src.agent_core.agents.settings import AgentSpec
    from src.application.screening.contracts import Question
    from src.infrastructure.config.screening import ScreeningConfig, ScreeningTaskSection

__all__ = [
    'ScreeningBundle',
    'ScreeningConfigurationError',
    'ScreeningMisconfiguredError',
    'ScreeningSafetyConflict',
    'build_screening',
]

#: Идентификатор задачи проверки делегирования субагенту-ревьюеру.
REVIEWER_GATE_TASK: str = 'reviewer_gate'

#: Инструмент делегирования, который наблюдает задача.
_REVIEWER_GATE_TOOL: str = 'task_reviewer'

#: Известные задачи и их наблюдаемые инструменты; неизвестный ключ валит старт.
_TASK_TOOL_NAMES: dict[str, frozenset[str]] = {
    REVIEWER_GATE_TASK: frozenset({_REVIEWER_GATE_TOOL}),
}

#: Вопрос задачи `reviewer_gate`: нейтральная инструкция, версия фиксируется.
_REVIEWER_GATE_QUESTION = BinaryQuestion(
    id=REVIEWER_GATE_TASK,
    instructions=(
        'Проверяемый вызов — делегирование субагенту-ревьюеру. Оцени, нужен ли он: '
        'accept — вызов проверяет новый результат и не дублирует уже известный вердикт; '
        'reject — вызов лишний либо повторяет уже принятое решение.'
    ),
    version='reviewer-gate.v1',
)


class ScreeningMisconfiguredError(Exception):
    """Некорректная конфигурация screening-слоя с безопасной причиной для логов."""

    def __init__(self, reason: str) -> None:
        """Запомнить причину, пригодную для записи в лог без секретов."""
        super().__init__(reason)
        self.reason = reason


class ScreeningConfigurationError(ScreeningMisconfiguredError, ValueError):
    """Операционная ошибка конфигурации: неизвестная задача, backend или дубль."""


class ScreeningSafetyConflict(ScreeningMisconfiguredError):  # noqa: N818 - имя закреплено контрактом wiring
    """Наблюдаемый инструмент пересекается с побочным эффектом или HITL."""


@dataclass(frozen=True, slots=True)
class ScreeningBundle:
    """Собранный слой: binding для middleware и рантайм для контейнера."""

    binding: ScreeningBinding
    runtime: ScreeningRuntimePolicy


def build_screening(
    config: ScreeningConfig,
    *,
    side_effect_tools: Iterable[str],
    specs: Iterable[AgentSpec],
) -> ScreeningBundle | None:
    """Собрать слой при включённом флаге; выключенный слой не меняет графы.

    Args:
        config: Конфигурация слоя из `SCREENING_`.
        side_effect_tools: Инструменты побочного действия из composition root.
        specs: Зарегистрированные спеки: их `interrupt_on` и `side_effect_tools`
            образуют запрет для наблюдаемых инструментов.

    Returns:
        Готовый binding и рантайм либо `None`, если слой выключен.

    Raises:
        ScreeningConfigurationError: Неизвестная задача, недоступный в v1
            backend или повторяющаяся секция задачи.
        ScreeningSafetyConflict: Наблюдаемый инструмент требует HITL или имеет
            побочный эффект.
    """
    sections = _normalized_sections(config)
    _validate_known_tasks(sections)
    if not config.enabled:
        return None
    if config.backend != 'fake':
        raise ScreeningConfigurationError('screening: backend=typesafe не реализован в v1: нет адаптера и калибровки')

    tasks = _task_definitions(sections)
    monitored = frozenset(tool_name for task in tasks.values() for tool_name in task.tool_names)
    _validate_monitored_tools(monitored, forbidden=_forbidden_tools(side_effect_tools, specs))

    runtime = ScreeningRuntimePolicy(config)
    observer = ScreeningObserver()
    service = ScreeningService(
        deadline_s=config.timeout_ms / 1000,
        max_questions=config.max_questions,
        max_context_chars=config.max_context_chars,
    )
    gateway = ToolScreeningGateway(
        model=FakeScreeningModel(),
        service=service,
        telemetry=observer,
        runtime=runtime,
        tasks=tasks,
        backend=config.backend,
    )
    return ScreeningBundle(
        binding=ScreeningBinding(port=gateway, monitored_tools=monitored),
        runtime=runtime,
    )


def _normalized_sections(config: ScreeningConfig) -> dict[str, ScreeningTaskSection]:
    """Проиндексировать секции задач без учёта регистра ключа.

    Raises:
        ScreeningConfigurationError: Две секции после нормализации совпадают.
    """
    sections: dict[str, ScreeningTaskSection] = {}
    for raw_name, section in config.tasks.items():
        name = raw_name.strip().lower()
        if name in sections:
            raise ScreeningConfigurationError(f'screening: повторяющаяся задача после нормализации: {name}')
        sections[name] = section
    return sections


def _validate_known_tasks(sections: dict[str, ScreeningTaskSection]) -> None:
    """Отвергнуть ключи задач, которых нет в определениях слоя.

    Raises:
        ScreeningConfigurationError: Конфигурация называет неизвестную задачу.
    """
    unknown = sorted(set(sections) - set(_TASK_TOOL_NAMES))
    if unknown:
        raise ScreeningConfigurationError(f'screening: неизвестные задачи в конфигурации: {unknown}')


def _task_definitions(sections: dict[str, ScreeningTaskSection]) -> dict[str, ScreeningTaskDefinition]:
    """Собрать определения только включённых задач."""
    definitions: dict[str, ScreeningTaskDefinition] = {}
    for task_id, section in sections.items():
        if not section.enabled:
            continue
        definitions[task_id] = ScreeningTaskDefinition(
            task_id=task_id,
            tool_names=_TASK_TOOL_NAMES[task_id],
            questions=_task_questions(task_id),
            policy=ScreeningTaskPolicy(
                task_id=task_id,
                accept_threshold=section.accept_threshold,
                calibration_id=section.calibration_id,
            ),
        )
    return definitions


def _task_questions(task_id: str) -> tuple[Question, ...]:
    """Вернуть вопросы задачи; набор фиксирован определением, а не конфигом."""
    if task_id == REVIEWER_GATE_TASK:
        return (_REVIEWER_GATE_QUESTION,)
    raise ScreeningConfigurationError(f'screening: у задачи {task_id!r} нет вопросов')


def _forbidden_tools(side_effect_tools: Iterable[str], specs: Iterable[AgentSpec]) -> frozenset[str]:
    """Собрать инструменты, которые screening не имеет права наблюдать."""
    forbidden = set(side_effect_tools)
    for spec in _iter_specs(specs):
        capabilities = spec.capabilities
        forbidden.update(capabilities.interrupt_on)
        forbidden.update(capabilities.side_effect_tools)
    return frozenset(forbidden)


def _iter_specs(specs: Iterable[AgentSpec]) -> Iterator[AgentSpec]:
    """Обойти корневые спеки и их саб-агентов."""
    stack = list(specs)
    while stack:
        spec = stack.pop()
        yield spec
        stack.extend(spec.capabilities.subagents)


def _validate_monitored_tools(monitored: frozenset[str], *, forbidden: frozenset[str]) -> None:
    """Запретить screening на инструментах с побочным эффектом или HITL.

    Raises:
        ScreeningSafetyConflict: Наблюдаемый инструмент входит в запрещённый набор.
    """
    overlap = sorted(monitored & forbidden)
    if overlap:
        raise ScreeningSafetyConflict(
            'screening: наблюдаемые инструменты не могут требовать HITL или иметь побочный эффект: '
            + ', '.join(overlap)
        )
