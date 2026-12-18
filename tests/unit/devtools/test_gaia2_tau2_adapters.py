"""Локальные GAIA2/tau2 адаптеры: environment tools, user simulator и оценка."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path  # noqa: TC003 - Path используется только в аннотациях тестов
from typing import Any

from devtools.bench.gaia2_env import (
    Gaia2Environment,
    Gaia2Scenario,
    build_gaia2_tools,
    evaluate_gaia2,
    load_gaia2_scenario_file,
)
from devtools.bench.tau2_env import (
    Tau2Environment,
    Tau2UserSimulator,
    build_tau2_tools,
    evaluate_tau2,
    load_tau2_tasks,
)
from devtools.bench.wrappers import gaia2_agent, tau2_agent
from langchain_core.messages import AIMessage, HumanMessage


def _gaia_scenario() -> dict[str, Any]:
    return {
        'metadata': {'definition': {'scenario_id': 'scenario_demo', 'start_time': 1728975600.0, 'duration': 100.0}},
        'apps': [
            {
                'name': 'AgentUserInterface',
                'class_name': 'AgentUserInterface',
                'app_state': {'messages': []},
            },
            {
                'name': 'Contacts',
                'class_name': 'Contacts',
                'app_state': {
                    'contacts': {
                        'c1': {'first_name': 'Astrid', 'city_living': 'Stockholm', 'age': 23},
                    }
                },
            },
            {
                'name': 'Emails',
                'class_name': 'EmailClientV2',
                'app_state': {'folders': {'INBOX': {'emails': [{'id': 'e1', 'subject': 'Hello'}]}}},
            },
            {
                'name': 'Files',
                'class_name': 'SandboxLocalFileSystem',
                'app_state': {'files': {'name': '/', 'type': 'directory', 'children': []}},
            },
        ],
        'events': [
            {
                'class_name': 'Event',
                'event_type': 'USER',
                'action': {
                    'app': 'AgentUserInterface',
                    'function': 'send_message_to_agent',
                    'args': [{'name': 'content', 'value': 'What is the average age?'}],
                },
            },
            {
                'class_name': 'OracleEvent',
                'event_type': 'AGENT',
                'action': {
                    'app': 'AgentUserInterface',
                    'function': 'send_message_to_user',
                    'args': [{'name': 'content', 'value': '45'}],
                },
            },
            {
                'class_name': 'OracleEvent',
                'event_type': 'AGENT',
                'action': {
                    'app': 'Emails',
                    'function': 'send_email',
                    'args': [
                        {'name': 'recipients', 'value': '["a@example.com"]'},
                        {'name': 'subject', 'value': 'Report'},
                    ],
                },
            },
        ],
    }


def test_gaia2_environment_tools_read_and_mutate_state() -> None:
    """GAIA2 tools читают приложения, мутируют Files/Emails и возвращают ошибки."""
    env = Gaia2Environment(_gaia_scenario())
    tools = {tool.name: tool for tool in build_gaia2_tools(env)}

    apps = tools['gaia2_list_apps'].invoke({})
    contacts = tools['gaia2_read_app'].invoke({'app': 'Contacts', 'query': 'stockholm'})
    write = tools['gaia2_act'].invoke(
        {'app': 'Files', 'action': 'write_file', 'arguments': {'path': '/workspace/out.txt', 'content': 'hi'}}
    )
    files = tools['gaia2_read_app'].invoke({'app': 'Files', 'query': 'out'})
    sent = tools['gaia2_act'].invoke(
        {
            'app': 'Emails',
            'action': 'send_email',
            'arguments': {'recipients': ['a@example.com'], 'subject': 'Report'},
        }
    )
    bad = tools['gaia2_read_app'].invoke({'app': 'UnknownApp'})

    assert {item['name'] for item in apps['apps']} == {'AgentUserInterface', 'Contacts', 'Emails', 'Files'}
    assert contacts['data']['contacts'][0]['first_name'] == 'Astrid'
    assert write['data']['mutated'] is True
    assert files['data']['files'] == ['/workspace/out.txt']
    assert sent['data']['mutated'] is True
    assert bad['status'] == 'error'
    assert bad['error_code'] == 'invalid_argument'
    assert len(env.action_log) == 2


def test_gaia2_evaluator_and_wrapper_score_oracle_events() -> None:
    """Evaluator сверяет ответ и действия с OracleEvent; wrapper пишет канонический trial."""
    scenario = Gaia2Scenario(task_id='scenario_demo', config='search', scenario=_gaia_scenario())
    env = Gaia2Environment(scenario.scenario)
    env.act('Emails', 'send_email', {'recipients': ['a@example.com'], 'subject': 'Report'})
    result = evaluate_gaia2(env, scenario.scenario, 'Average age is 45')

    assert result['score'] == 1.0
    assert result['passed'] is True

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            return {'messages': [HumanMessage(content=prompt), AIMessage(content='45')]}

    async def _factory(**kwargs: Any) -> Any:
        env_inside: Gaia2Environment = kwargs['env']
        env_inside.act('Emails', 'send_email', {'recipients': ['a@example.com'], 'subject': 'Report'})
        return _Handle()

    row, details = asyncio.run(
        gaia2_agent._run_scenario(
            scenario,
            gaia2_agent.Gaia2WrapperOptions(timeout_sec=10),
            run_id='run1',
            model_factory=object,
            handle_factory=_factory,
        )
    )

    assert row['status'] == 'passed'
    assert row['score'] == 1.0
    assert row['category'] == 'search'
    assert details['evaluation']['actions_matched'] == 1
    assert details['actions'][0]['action'] == 'send_email'


def test_gaia2_scenario_file_loader(tmp_path: Path) -> None:
    """JSON-файл сценариев позволяет запускать адаптер без pyarrow."""
    path = tmp_path / 'scenarios.json'
    path.write_text(
        json.dumps({'scenarios': [{'task_id': 's1', 'config': 'time', 'scenario': _gaia_scenario()}]}),
        encoding='utf-8',
    )

    scenarios = load_gaia2_scenario_file(path)

    assert [item.task_id for item in scenarios] == ['s1']
    assert scenarios[0].prompt == 'What is the average age?'


def _tau2_domain(tmp_path: Path) -> Path:
    domain = tmp_path / 'data' / 'tau2' / 'domains' / 'mock'
    domain.mkdir(parents=True)
    (domain / 'policy.md').write_text('1. Only existing users can create tasks.', encoding='utf-8')
    (domain / 'db.json').write_text(
        json.dumps({'users': {'user_1': {'name': 'Alice'}}, 'tasks': {}}),
        encoding='utf-8',
    )
    task = {
        'id': 't1',
        'user_scenario': {
            'instructions': {
                'reason_for_call': 'Create a task called Important Meeting for user_1.',
                'task_instructions': 'Confirm the task title and owner.',
            }
        },
        'evaluation_criteria': {
            'actions': [
                {
                    'name': 'create_task',
                    'arguments': {'user_id': 'user_1', 'title': 'Important Meeting'},
                }
            ],
            'communicate_info': ['Important Meeting'],
        },
    }
    (domain / 'tasks.json').write_text(json.dumps([task]), encoding='utf-8')
    return domain


def test_tau2_environment_tools_user_simulator_and_evaluator(tmp_path: Path) -> None:
    """tau2 tools читают policy/db, simulator ведёт диалог, evaluator сверяет criteria."""
    domain = _tau2_domain(tmp_path)
    tasks = load_tau2_tasks(tmp_path, 'mock')
    task = tasks[0]
    env = Tau2Environment(domain, task.task)
    tools = {tool.name: tool for tool in build_tau2_tools(env)}

    policy = tools['tau2_policy'].invoke({})
    collections = tools['tau2_list_collections'].invoke({})
    users = tools['tau2_db_query'].invoke({'collection': 'users', 'query': 'alice'})
    action = tools['tau2_action'].invoke(
        {'name': 'create_task', 'arguments': {'user_id': 'user_1', 'title': 'Important Meeting'}}
    )
    evaluation = evaluate_tau2(env, task.task, 'Created Important Meeting for user_1.')
    simulator = Tau2UserSimulator(task.task)

    assert 'Only existing users' in policy['policy']
    assert {'users', 'tasks'} <= set(collections['collections'])
    assert users['data']['items'][0]['name'] == 'Alice'
    assert action['data']['mutated'] is True
    assert evaluation['score'] == 1.0
    assert evaluation['passed'] is True
    assert simulator.initial_message().startswith('Create a task')
    assert simulator.next_message('Which user?') == 'Confirm the task title and owner.'
    assert simulator.next_message('Done') is None


def test_tau2_wrapper_runs_multi_turn_and_records_actions(tmp_path: Path) -> None:
    """Wrapper tau2 ведёт диалог с simulator, оценивает action и пишет trial."""
    domain = _tau2_domain(tmp_path)
    task = load_tau2_tasks(tmp_path, 'mock')[0]
    calls: list[str] = []

    class _Handle:
        async def ainvoke(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
            del kwargs
            calls.append(prompt)
            if len(calls) == 1:
                # Действие вызывается через env, переданный в фабрику.
                pass
            return {
                'messages': [
                    HumanMessage(content=prompt),
                    AIMessage(content='Created Important Meeting for user_1.'),
                ]
            }

    async def _factory(**kwargs: Any) -> Any:
        env: Tau2Environment = kwargs['env']
        env.act('create_task', {'user_id': 'user_1', 'title': 'Important Meeting'})
        return _Handle()

    row, details = asyncio.run(
        tau2_agent._run_task(
            task,
            domain,
            tau2_agent.Tau2WrapperOptions(domain='mock', timeout_sec=10, max_turns=2),
            run_id='run1',
            model_factory=object,
            handle_factory=_factory,
        )
    )

    assert len(calls) == 2
    assert row['status'] == 'passed'
    assert row['score'] == 1.0
    assert details['actions'][0]['name'] == 'create_task'
    assert details['evaluation']['actions_matched'] == 1
