"""Канонические продуктовые спецификации агентов платформы (`AgentSpec`).

Фиксирует ключевые режимы работы базового workspace:

    1. `assistant` (основной агент): универсальный помощник поверх durable-среды —
       ведёт план через `TodoListMiddleware` (`write_todos` -> панель задач в UI),
       читает и предлагает записи в память, ищет в вебе и работает с
       пользовательскими MCP-серверами.
    2. `support_assistant` (read-only): справка по продукту и диагностика
       собственного запуска без доступа к памяти, записи и пользовательским
       данным.
    3. `research_assistant` (системный, read-only): фоновое исследование по
       вопросу пользователя, запускается только серверным сценарием.
    4. `memory_curator` (системный, эфемерный): скрытый куратор файловой памяти
       без инструментов, ФС, скиллов и общего checkpointer.
    5. `skill_curator` (системный, эфемерный): скрытый куратор пользовательских
       скиллов со structured output и без инструментов, ФС, памяти и MCP.

`speculative_fork_assistant` — скрытая read-only спека спекулятивных веток:
composition root собирает её из смонтированной основной спеки.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from src.agent_core.agents.settings import AgentCapabilities, AgentSpec
from src.agent_core.memory.curator_contract import CuratorDecision
from src.agent_core.prompts.loader import load_system_prompt
from src.agent_core.skills import AGENT_SKILL_SOURCES
from src.agent_core.skills.curator_contract import SkillCuratorDecision

if TYPE_CHECKING:
    from collections.abc import Iterable

    from src.agent_core.registry.registry import AgentRegistry

#: Идентификатор основного агента workspace.
ASSISTANT_ID = 'assistant'

#: Идентификатор read-only агента поддержки (справка + диагностика запуска).
SUPPORT_ASSISTANT_ID = 'support_assistant'

#: Идентификатор системного агента фонового исследования.
RESEARCH_ASSISTANT_ID = 'research_assistant'

#: Идентификатор скрытого read-only агента спекулятивных веток.
SPECULATIVE_FORK_ASSISTANT_ID = 'speculative_fork_assistant'

#: Идентификатор скрытого эфемерного куратора файловой памяти.
MEMORY_CURATOR_ID = 'memory_curator'

#: Идентификатор скрытого эфемерного куратора пользовательских скиллов.
SKILL_CURATOR_ID = 'skill_curator'

ASSISTANT_SPEC = AgentSpec(
    name=ASSISTANT_ID,
    description='Универсальный ассистент workspace: план задач через todo_list, память пользователя, веб-поиск и пользовательские MCP-инструменты.',
    system_prompt=load_system_prompt('assistant'),
    capabilities=AgentCapabilities(
        todo_list=True,
        think=True,
        filesystem_mode='read_only',
        skills=AGENT_SKILL_SOURCES[ASSISTANT_ID],
        # Явный пустой набор: глобальный каталог критичности не превращает
        # обычный ответ общего агента в degraded.
        required_tools=(),
        allow_user_mcp=True,
        user_memory=True,
        product_memory=True,
    ),
    tags=('platform', 'assistant'),
    metadata={
        'ui_label': 'Ассистент',
        'ui_starter_label': 'Разобрать задачу и составить план',
        'ui_starter_message': 'Помоги разобраться с задачей: собери контекст, составь план и предложи первые шаги.',
    },
)

DEFAULT_PRODUCT_SPECS: tuple[AgentSpec, ...] = (ASSISTANT_SPEC,)

#: Read-only поддержка: регистрируется composition root только при флаге
#: `FeatureConfig.support_assistant`; в `DEFAULT_PRODUCT_SPECS` не входит.
SUPPORT_ASSISTANT_SPEC = AgentSpec(
    name=SUPPORT_ASSISTANT_ID,
    description='Поддержка продукта: ответы по справке и диагностика собственного запуска. Память, запись и пользовательские данные недоступны.',
    system_prompt=load_system_prompt('support_assistant'),
    capabilities=AgentCapabilities(
        todo_list=False,
        think=False,
        model_call_limit=30,
        tool_call_limit=12,
        filesystem_mode='none',
        allow_shell_execute=False,
        general_purpose_subagent=False,
        allow_user_mcp=False,
        required_tools=('search_product_docs', 'get_run_diagnostics'),
    ),
    tags=('platform', 'support'),
    metadata={
        'ui_label': 'Поддержка',
        'ui_starter_label': 'Разобраться с ошибкой или вопросом по продукту',
        'ui_starter_message': 'Помоги разобраться: опиши, что произошло, и я проверю справку и последний запуск.',
    },
)


#: Системный read-only агент фонового исследования: не входит в продуктовый
#: выбор и запускается только серверным сценарием исследовательской задачи.
RESEARCH_ASSISTANT_SPEC = AgentSpec(
    name=RESEARCH_ASSISTANT_ID,
    description='Фоновое исследование: read-only сбор оснований из публичного веба.',
    system_prompt=load_system_prompt('research_assistant'),
    capabilities=AgentCapabilities(
        todo_list=False,
        think=False,
        model_call_limit=20,
        tool_call_limit=15,
        filesystem_mode='read_only',
        allow_shell_execute=False,
        general_purpose_subagent=False,
        allow_user_mcp=False,
        interrupt_on={},
        required_tools=(),
        product_memory=True,
    ),
    allowed_roles=('system',),
    tags=('platform', 'research', 'system'),
    metadata={'system_only': True},
)

RESEARCH_SYSTEM_SPECS: tuple[AgentSpec, ...] = (RESEARCH_ASSISTANT_SPEC,)

#: Скрытый куратор файловой памяти: не продуктовый выбор, без инструментов,
#: файлов и памяти; собирается эфемерно без общего checkpointer и не прогревается.
MEMORY_CURATOR_SPEC = AgentSpec(
    name=MEMORY_CURATOR_ID,
    description='Скрытый куратор файловой памяти: обновляет .md-файлы пользователя по новому окну данных.',
    system_prompt=load_system_prompt('memory_curator'),
    tools=(),
    response_format=CuratorDecision,
    capabilities=AgentCapabilities(
        todo_list=False,
        think=False,
        filesystem_mode='none',
        allow_shell_execute=False,
        general_purpose_subagent=False,
        allow_user_mcp=False,
        interrupt_on={},
        skills=(),
        memory=(),
        subagents=(),
        required_tools=(),
    ),
    allowed_roles=('system',),
    tags=('platform', 'memory', 'system'),
    metadata={'system_only': True, 'ephemeral': True},
)

#: Скрытый куратор пользовательских скиллов: не продуктовый выбор, без
#: инструментов, файлов и памяти; собирается эфемерно без checkpointer.
SKILL_CURATOR_SPEC = AgentSpec(
    name=SKILL_CURATOR_ID,
    description='Скрытый куратор пользовательских скиллов: предлагает создать или обновить скилл по новому окну разговоров.',
    system_prompt=load_system_prompt('skill_curator'),
    tools=(),
    response_format=SkillCuratorDecision,
    capabilities=AgentCapabilities(
        todo_list=False,
        think=False,
        filesystem_mode='none',
        allow_shell_execute=False,
        general_purpose_subagent=False,
        allow_user_mcp=False,
        interrupt_on={},
        skills=(),
        memory=(),
        subagents=(),
        required_tools=(),
    ),
    allowed_roles=('system',),
    tags=('platform', 'skills', 'system'),
    metadata={'system_only': True, 'ephemeral': True},
)

CURATOR_SYSTEM_SPECS: tuple[AgentSpec, ...] = (MEMORY_CURATOR_SPEC, SKILL_CURATOR_SPEC)


def _known_subagent_prompt_keys(specs: tuple[AgentSpec, ...]) -> set[str]:
    """Собрать все пары `<agent>/<subagent>` из дерева спек."""
    keys: set[str] = set()
    for spec in specs:
        for subagent in spec.capabilities.subagents:
            keys.add(f'{spec.name}/{subagent.name}')
            keys.update(_known_subagent_prompt_keys((subagent,)))
    return keys


def _inject_side_effect_tools(spec: AgentSpec, names: frozenset[str]) -> AgentSpec:
    """Передать спеке набор side-effect инструментов из composition root.

    `agent_core` не знает продуктовых имён, поэтому набор приходит данными.
    Инъекция рекурсивна: валидатор ревьюера и политика HITL субагента видят
    тот же набор, что и родитель.
    """
    capabilities = spec.capabilities
    subagents = tuple(_inject_side_effect_tools(sub, names) for sub in capabilities.subagents)
    updated_capabilities = capabilities.model_copy(
        update={
            'side_effect_tools': tuple(sorted(names)),
            'subagents': subagents,
        }
    )
    return spec.model_copy(update={'capabilities': updated_capabilities})


def register_default_specs(
    registry: AgentRegistry,
    *,
    side_effect_tools: Iterable[str] = (),
) -> AgentRegistry:
    """Зарегистрировать канонические продуктовые `AgentSpec` в переданном реестре (идемпотентно).

    Заодно загружает переопределения промптов субагентов из конфигурации и
    отвергает неизвестный ключ: опечатка в `[subagent_prompts]` — ошибка
    сборки, а не тихий фолбэк.

    Args:
        registry: Реестр агентов.
        side_effect_tools: Инструменты побочного действия из composition root;
            нужны для валидации ретраев и политик без продуктовых имён в ядре.
    """
    from src.agent_core.prompts import (  # noqa: PLC0415 - разрыв импортного цикла registry ↔ prompts
        load_configured_subagent_prompts,
    )

    injected = frozenset(side_effect_tools)
    prompts = load_configured_subagent_prompts()
    prompts.validate_subagent_prompt_keys(_known_subagent_prompt_keys(DEFAULT_PRODUCT_SPECS))
    for idx, spec in enumerate(DEFAULT_PRODUCT_SPECS):
        if spec.name not in registry.names():
            registry.register(_inject_side_effect_tools(spec, injected), is_default=(idx == 0))
    for spec in RESEARCH_SYSTEM_SPECS:
        if spec.name not in registry.names():
            registry.register(_inject_side_effect_tools(spec, injected))
    for spec in CURATOR_SYSTEM_SPECS:
        if spec.name not in registry.names():
            registry.register(_inject_side_effect_tools(spec, injected))
    return registry


__all__ = [
    'ASSISTANT_ID',
    'ASSISTANT_SPEC',
    'CURATOR_SYSTEM_SPECS',
    'DEFAULT_PRODUCT_SPECS',
    'MEMORY_CURATOR_ID',
    'MEMORY_CURATOR_SPEC',
    'RESEARCH_ASSISTANT_ID',
    'RESEARCH_ASSISTANT_SPEC',
    'RESEARCH_SYSTEM_SPECS',
    'SKILL_CURATOR_ID',
    'SKILL_CURATOR_SPEC',
    'SPECULATIVE_FORK_ASSISTANT_ID',
    'SUPPORT_ASSISTANT_ID',
    'SUPPORT_ASSISTANT_SPEC',
    'register_default_specs',
]
