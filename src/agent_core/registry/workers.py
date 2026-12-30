"""Декларативные sandbox-воркеры: код, данные, документы и benchmark-интеграции.

Спеки намеренно не содержат продуктовых инструментов: `AsyncSubAgentSpec`
декларативен, а toolsets аналитиков собирает composition root и передаёт в
`AsyncSubAgentSpec.tools` только своим воркерам. `integration_worker` с
CLI-шимами gws/gh подключается только benchmark-wrapper-ом. Основные
продуктовые агенты инструментов анализа данных и документов не получают — они
только делегируют фоновые задачи через `start_async_task`.

Внутренние id воркеров (`subagent.<name>`) используются реестром и скрытым
запуском `app.runs`, а короткое `agent_type` (`<name>`) — аргументом
`subagent_type` инструмента и серверным allowlist задач.
"""

from __future__ import annotations

from src.agent_core.agents.settings import AgentCapabilities, AsyncSubAgentSpec
from src.agent_core.prompts import load_system_prompt

__all__ = [
    'CODE_WORKER_AGENT_ID',
    'CODE_WORKER_ID',
    'CODE_WORKER_SUBAGENT',
    'DATA_ANALYST_AGENT_ID',
    'DATA_ANALYST_ID',
    'DATA_ANALYST_SUBAGENT',
    'DOC_ANALYST_AGENT_ID',
    'DOC_ANALYST_ID',
    'DOC_ANALYST_SUBAGENT',
    'INTEGRATION_WORKER_AGENT_ID',
    'INTEGRATION_WORKER_ID',
    'INTEGRATION_WORKER_SUBAGENT',
    'SUBAGENT_AGENT_ID_PREFIX',
    'worker_agent_id',
]

#: Префикс внутреннего id воркера в `AgentRegistry` и скрытых запусках.
SUBAGENT_AGENT_ID_PREFIX = 'subagent.'

CODE_WORKER_ID = 'code_worker'
DATA_ANALYST_ID = 'data_analyst'
DOC_ANALYST_ID = 'doc_analyst'
INTEGRATION_WORKER_ID = 'integration_worker'

CODE_WORKER_AGENT_ID = f'{SUBAGENT_AGENT_ID_PREFIX}{CODE_WORKER_ID}'
DATA_ANALYST_AGENT_ID = f'{SUBAGENT_AGENT_ID_PREFIX}{DATA_ANALYST_ID}'
DOC_ANALYST_AGENT_ID = f'{SUBAGENT_AGENT_ID_PREFIX}{DOC_ANALYST_ID}'
INTEGRATION_WORKER_AGENT_ID = f'{SUBAGENT_AGENT_ID_PREFIX}{INTEGRATION_WORKER_ID}'


def worker_agent_id(name: str) -> str:
    """Нормализовать короткое имя или внутренний id воркера в `subagent.<name>`."""
    normalized = name.strip()
    return normalized if normalized.startswith(SUBAGENT_AGENT_ID_PREFIX) else f'{SUBAGENT_AGENT_ID_PREFIX}{normalized}'


def _worker_capabilities(*, allow_shell_execute: bool) -> AgentCapabilities:
    """Общие лимиты и ограничения специализированного sandbox-воркера."""
    return AgentCapabilities(
        todo_list=False,
        filesystem_mode='all',
        allow_shell_execute=allow_shell_execute,
        allow_user_mcp=False,
        model_call_limit=30,
        tool_call_limit=25,
        interrupt_on={},
    )


CODE_WORKER_SUBAGENT = AsyncSubAgentSpec(
    name=CODE_WORKER_AGENT_ID,
    description=(
        'Изолированный исполнитель кода и файловых операций в sandbox /workspace: '
        'создаёт и правит файлы, запускает команды и проверяет результат. '
        'Делегируй законченную задачу: опиши входные файлы, требуемый результат и критерии проверки.'
    ),
    system_prompt=load_system_prompt('subagents/workers/code_worker'),
    capabilities=_worker_capabilities(allow_shell_execute=True),
    workspace_access='exclusive',
    update_strategy='enqueue',
    deadline_sec=1800,
    allowed_roles=('system',),
    tags=('platform', 'subagent', 'system'),
    metadata={'system_only': True},
)


DATA_ANALYST_SUBAGENT = AsyncSubAgentSpec(
    name=DATA_ANALYST_AGENT_ID,
    description=(
        'Аналитик табличных данных в sandbox /workspace: инспекция CSV/XLSX/JSON/Parquet, '
        'SQL-запросы к данным, построение графиков и экспорт артефактов. '
        'Делегируй законченную задачу: путь к данным, вопрос, требуемый формат сводки и артефактов.'
    ),
    system_prompt=load_system_prompt('subagents/workers/data_analyst'),
    capabilities=_worker_capabilities(allow_shell_execute=False),
    workspace_access='artifacts',
    update_strategy='interrupt',
    deadline_sec=900,
    allowed_roles=('system',),
    tags=('platform', 'subagent', 'system'),
    metadata={'system_only': True},
)


DOC_ANALYST_SUBAGENT = AsyncSubAgentSpec(
    name=DOC_ANALYST_AGENT_ID,
    description=(
        'Аналитик документов в sandbox /workspace: извлечение текста из PDF/DOCX/PPTX/HTML, '
        'поиск фрагментов с локаторами в больших документах, логах и транскриптах. '
        'Делегируй законченную задачу: путь к файлу, что найти/извлечь и формат сводки.'
    ),
    system_prompt=load_system_prompt('subagents/workers/doc_analyst'),
    capabilities=_worker_capabilities(allow_shell_execute=False),
    workspace_access='artifacts',
    update_strategy='interrupt',
    deadline_sec=900,
    allowed_roles=('system',),
    tags=('platform', 'subagent', 'system'),
    metadata={'system_only': True},
)


INTEGRATION_WORKER_SUBAGENT = AsyncSubAgentSpec(
    name=INTEGRATION_WORKER_AGENT_ID,
    description=(
        'Исполнитель benchmark-интеграций в sandbox /workspace: работает с CLI gws (Gmail, Calendar, '
        'Drive, Tasks) и gh (GitHub issues/PR) через фиктивные сервисы и готовит итоговый отчёт. '
        'Делегируй законченную задачу: сервис, что прочитать/сделать и имя файла отчёта.'
    ),
    system_prompt=load_system_prompt('subagents/workers/integration_worker'),
    capabilities=_worker_capabilities(allow_shell_execute=True),
    workspace_access='exclusive',
    update_strategy='enqueue',
    deadline_sec=1800,
    allowed_roles=('system',),
    tags=('platform', 'subagent', 'system'),
    metadata={'system_only': True},
)
