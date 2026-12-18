"""Декларативные sandbox-субагенты: код, данные, документы и benchmark-интеграции.

Спеки намеренно не содержат продуктовых инструментов: `AgentSpec` декларативен,
а toolsets аналитиков собирает composition root и передаёт в `SubAgentSpec.tools`
только своим субагентам. `integration_worker` с CLI-шимами gws/gh подключается
только benchmark-wrapper-ом. Основные продуктовые агенты инструментов анализа
данных и документов не получают — они только делегируют задачи через `task_*`.
"""

from __future__ import annotations

from src.agent_core.agents.settings import AgentCapabilities, SubAgentSpec
from src.agent_core.prompts import load_system_prompt

__all__ = [
    'CODE_WORKER_ID',
    'CODE_WORKER_SUBAGENT',
    'DATA_ANALYST_ID',
    'DATA_ANALYST_SUBAGENT',
    'DOC_ANALYST_ID',
    'DOC_ANALYST_SUBAGENT',
    'INTEGRATION_WORKER_ID',
    'INTEGRATION_WORKER_SUBAGENT',
]

CODE_WORKER_ID = 'code_worker'
DATA_ANALYST_ID = 'data_analyst'
DOC_ANALYST_ID = 'doc_analyst'
INTEGRATION_WORKER_ID = 'integration_worker'


CODE_WORKER_SUBAGENT = SubAgentSpec(
    name=CODE_WORKER_ID,
    description=(
        'Изолированный исполнитель кода и файловых операций в sandbox /workspace: '
        'создаёт и правит файлы, запускает команды и проверяет результат. '
        'Делегируй законченную задачу: опиши входные файлы, требуемый результат и критерии проверки.'
    ),
    system_prompt=load_system_prompt('subagents/workers/code_worker'),
    capabilities=AgentCapabilities(
        todo_list=False,
        filesystem_mode='all',
        allow_shell_execute=True,
        allow_user_mcp=False,
        general_purpose_subagent=False,
        model_call_limit=30,
        tool_call_limit=25,
        interrupt_on={},
    ),
)


DATA_ANALYST_SUBAGENT = SubAgentSpec(
    name=DATA_ANALYST_ID,
    description=(
        'Аналитик табличных данных в sandbox /workspace: инспекция CSV/XLSX/JSON/Parquet, '
        'SQL-запросы к данным, построение графиков и экспорт артефактов. '
        'Делегируй законченную задачу: путь к данным, вопрос, требуемый формат сводки и артефактов.'
    ),
    system_prompt=load_system_prompt('subagents/workers/data_analyst'),
    capabilities=AgentCapabilities(
        todo_list=False,
        filesystem_mode='all',
        allow_shell_execute=False,
        allow_user_mcp=False,
        general_purpose_subagent=False,
        model_call_limit=30,
        tool_call_limit=25,
        interrupt_on={},
    ),
)


DOC_ANALYST_SUBAGENT = SubAgentSpec(
    name=DOC_ANALYST_ID,
    description=(
        'Аналитик документов в sandbox /workspace: извлечение текста из PDF/DOCX/PPTX/HTML, '
        'поиск фрагментов с локаторами в больших документах, логах и транскриптах. '
        'Делегируй законченную задачу: путь к файлу, что найти/извлечь и формат сводки.'
    ),
    system_prompt=load_system_prompt('subagents/workers/doc_analyst'),
    capabilities=AgentCapabilities(
        todo_list=False,
        filesystem_mode='all',
        allow_shell_execute=False,
        allow_user_mcp=False,
        general_purpose_subagent=False,
        model_call_limit=30,
        tool_call_limit=25,
        interrupt_on={},
    ),
)


INTEGRATION_WORKER_SUBAGENT = SubAgentSpec(
    name=INTEGRATION_WORKER_ID,
    description=(
        'Исполнитель benchmark-интеграций в sandbox /workspace: работает с CLI gws (Gmail, Calendar, '
        'Drive, Tasks) и gh (GitHub issues/PR) через фиктивные сервисы и готовит итоговый отчёт. '
        'Делегируй законченную задачу: сервис, что прочитать/сделать и имя файла отчёта.'
    ),
    system_prompt=load_system_prompt('subagents/workers/integration_worker'),
    capabilities=AgentCapabilities(
        todo_list=False,
        filesystem_mode='all',
        allow_shell_execute=True,
        allow_user_mcp=False,
        general_purpose_subagent=False,
        model_call_limit=30,
        tool_call_limit=25,
        interrupt_on={},
    ),
)
