# ruff: noqa: D107, TC003 - benchmark environment adapter
"""Локальная среда tau2: доменные данные, tools, user simulator и оценка.

Адаптер читает `policy.md`, `db.json`, `documents/` и `tasks.json` домена
`tau2-bench` и даёт агенту generic-инструменты `tau2_policy`, `tau2_list_collections`,
`tau2_db_query`, `tau2_documents_search`, `tau2_action`. `Tau2UserSimulator`
подаёт начальное сообщение пользователя и уточнения из `user_scenario.instructions`,
а `evaluate_tau2` сверяет журнал действий и финальный ответ с
`evaluation_criteria` (actions/communicate_info). Это локальный dev-адаптер;
официальный reward считает `tau2` CLI/evaluator.
"""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Protocol

from pydantic import BaseModel, Field

__all__ = [
    'Tau2Environment',
    'Tau2Task',
    'Tau2UserSimulator',
    'build_tau2_tools',
    'evaluate_tau2',
    'load_tau2_tasks',
]

_MAX_TEXT = 12_000
_POLICY_LIMIT = 16_000


def _truncate(value: Any, limit: int = _MAX_TEXT) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + '…'
    if isinstance(value, list):
        return value[:50]
    if isinstance(value, dict):
        return {str(key): value[key] for key in list(value)[:50]}
    return value


def _policy_text(domain_dir: Path) -> str:
    for name in ('policy.md', 'main_policy.md', 'main_policy_solo.md', 'agent_directed_policy.md'):
        path = domain_dir / name
        if path.is_file():
            return path.read_text(encoding='utf-8')[: _POLICY_LIMIT + 1]
    return ''


class Tau2Task:
    """Задача tau2 с id, доменом, исходным описанием и инструкциями пользователя."""

    __slots__ = ('config', 'domain', 'prompt', 'task')

    def __init__(self, *, domain: str, task: dict[str, Any]) -> None:
        self.domain = domain
        self.task = task
        self.config = domain
        self.prompt = _initial_user_message(task)

    @property
    def task_id(self) -> str:
        """Идентификатор задачи."""
        return str(self.task.get('id') or '')


def _instructions_parts(task: dict[str, Any]) -> tuple[str, str]:
    raw_scenario = task.get('user_scenario')
    scenario = raw_scenario if isinstance(raw_scenario, dict) else {}
    instructions = scenario.get('instructions')
    if isinstance(instructions, str):
        return str(instructions).strip(), ''
    if isinstance(instructions, dict):
        initial = ' '.join(
            str(instructions.get(key) or '').strip()
            for key in ('reason_for_call', 'known_info')
            if str(instructions.get(key) or '').strip()
        )
        followup = str(instructions.get('task_instructions') or '').strip()
        return initial or followup, followup
    return str(task.get('ticket') or '').strip(), ''


def _initial_user_message(task: dict[str, Any]) -> str:
    initial, followup = _instructions_parts(task)
    return initial or followup or 'Помогите, пожалуйста, решить мою задачу.'


class Tau2UserSimulator:
    """Детерминированный user simulator поверх `user_scenario.instructions`.

    Адаптер можно заменить на LLM-симулятор, передав `reply_fn`, не меняя
    цикл wrapper-а: `initial_message()` и `next_message()` — минимальный контракт.
    """

    def __init__(self, task: dict[str, Any], *, reply_fn: Any | None = None) -> None:
        self._initial, self._followup = _instructions_parts(task)
        self._reply_fn = reply_fn
        self._turn = 0

    def initial_message(self) -> str:
        """Вернуть первое сообщение пользователя."""
        return self._initial or self._followup or 'Помогите, пожалуйста, решить мою задачу.'

    def next_message(self, assistant_text: str) -> str | None:
        """Вернуть следующее сообщение пользователя либо None, если диалог завершён."""
        self._turn += 1
        if callable(self._reply_fn):
            result = self._reply_fn(assistant_text, self._turn)
            return str(result) if result else None
        if self._turn == 1 and self._followup and self._followup != self._initial:
            return self._followup
        return None


class Tau2Environment:
    """In-process доменное состояние tau2 и журнал действий агента."""

    def __init__(self, domain_dir: Path, task: dict[str, Any]) -> None:
        self._domain_dir = domain_dir
        self._task = task
        self._policy = _policy_text(domain_dir)
        db_path = domain_dir / 'db.json'
        state: dict[str, Any] = {}
        if db_path.is_file():
            loaded = json.loads(db_path.read_text(encoding='utf-8'))
            if isinstance(loaded, dict):
                state = loaded
        initial = task.get('initial_state')
        if isinstance(initial, dict):
            initialization = initial.get('initialization_data')
            if isinstance(initialization, dict):
                state.update(copy.deepcopy(initialization))
        self._state = state
        self._documents: list[dict[str, Any]] | None = None
        self.action_log: list[dict[str, Any]] = []

    @property
    def policy_text(self) -> str:
        """Текст политики домена."""
        return self._policy

    def list_collections(self) -> list[str]:
        """Вернуть коллекции доменной БД."""
        return sorted(self._state)

    def query_db(self, collection: str = '', query: str = '', limit: int = 20) -> dict[str, Any]:
        """Прочитать коллекцию/запись доменной БД с фильтром по подстроке."""
        max_items = max(1, min(int(limit), 50))
        needle = query.strip().lower()
        if not collection:
            return {'collections': self.list_collections()}
        if collection not in self._state:
            raise ValueError(
                f'неизвестная коллекция tau2: {collection}; доступны: {", ".join(self.list_collections())}'
            )
        value = self._state[collection]
        if isinstance(value, dict):
            items = list(value.values())
        elif isinstance(value, list):
            items = value
        else:
            items = [value]
        if needle:
            items = [item for item in items if needle in json.dumps(item, ensure_ascii=False).lower()]
        return {'collection': collection, 'count': len(items), 'items': _truncate(items[:max_items])}

    def _load_documents(self) -> list[dict[str, Any]]:
        if self._documents is not None:
            return self._documents
        documents: list[dict[str, Any]] = []
        directory = self._domain_dir / 'documents'
        if directory.is_dir():
            for path in sorted(directory.glob('*.json')):
                try:
                    loaded = json.loads(path.read_text(encoding='utf-8'))
                except OSError, ValueError:
                    continue
                if isinstance(loaded, dict):
                    documents.append({'id': loaded.get('id') or path.stem, **loaded})
                elif isinstance(loaded, list):
                    documents.extend(item for item in loaded if isinstance(item, dict))
        self._documents = documents
        return documents

    def search_documents(self, query: str, limit: int = 5) -> dict[str, Any]:
        """Найти документы домена (например banking_knowledge) по подстроке."""
        needle = query.strip().lower()
        max_items = max(1, min(int(limit), 20))
        hits = []
        for document in self._load_documents():
            text = json.dumps(document, ensure_ascii=False)
            if not needle or needle in text.lower():
                hits.append(
                    {
                        'id': document.get('id'),
                        'title': document.get('title') or document.get('name') or document.get('id'),
                        'snippet': _truncate(text, 1500),
                    }
                )
            if len(hits) >= max_items:
                break
        return {'query': query, 'count': len(hits), 'documents': hits}

    def act(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Записать доменное действие агента."""
        action_name = str(name or '').strip()
        if not action_name:
            raise ValueError('пустое действие tau2')
        args = dict(arguments or {})
        self.action_log.append({'name': action_name, 'arguments': args})
        mutated = False
        if action_name == 'create_task' and isinstance(self._state.get('tasks'), dict):
            task_id = f'task_{len(self._state["tasks"]) + 1}'
            self._state['tasks'][task_id] = {
                'title': args.get('title', ''),
                'user_id': args.get('user_id', ''),
                'status': 'pending',
            }
            mutated = True
        return {'recorded': True, 'mutated': mutated, 'name': action_name}


class _Tau2QueryArgs(BaseModel):
    collection: str = Field(default='', max_length=120, description='Коллекция db.json; пусто — список коллекций.')
    query: str = Field(default='', max_length=300, description='Подстрока фильтра.')
    limit: int = Field(default=20, ge=1, le=50)


class _Tau2ActionArgs(BaseModel):
    name: str = Field(min_length=1, max_length=120, description='Имя доменного действия tau2.')
    arguments: dict[str, Any] = Field(default_factory=dict, description='Аргументы действия.')


class _Tau2DocArgs(BaseModel):
    query: str = Field(min_length=1, max_length=300, description='Поисковый запрос по документам домена.')
    limit: int = Field(default=5, ge=1, le=20)


class _Tau2ReplyFn(Protocol):
    def __call__(self, assistant_text: str, turn: int) -> str | None: ...


def build_tau2_tools(env: Tau2Environment) -> tuple[Any, ...]:
    """Собрать generic-инструменты домена tau2."""
    from langchain_core.tools import StructuredTool  # noqa: PLC0415 - тяжёлый импорт только при сборке tools

    def policy() -> dict[str, Any]:
        """Вернуть политику домена tau2."""
        return {'status': 'ok', 'policy': env.policy_text or 'Политика домена не задана.'}

    def list_collections() -> dict[str, Any]:
        """Перечислить коллекции доменной БД."""
        return {'status': 'ok', 'collections': env.list_collections()}

    def query_db(collection: str = '', query: str = '', limit: int = 20) -> dict[str, Any]:
        """Прочитать коллекцию доменной БД."""
        try:
            return {'status': 'ok', 'data': env.query_db(collection, query=query, limit=limit)}
        except ValueError as exc:
            return {'status': 'error', 'error_code': 'invalid_argument', 'message': str(exc)}

    def documents_search(query: str, limit: int = 5) -> dict[str, Any]:
        """Найти документы домена."""
        return {'status': 'ok', 'data': env.search_documents(query, limit=limit)}

    def act(name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Записать доменное действие tau2."""
        try:
            return {'status': 'ok', 'data': env.act(name, arguments or {})}
        except ValueError as exc:
            return {'status': 'error', 'error_code': 'invalid_argument', 'message': str(exc)}

    return (
        StructuredTool.from_function(func=policy, name='tau2_policy', description='Политика домена tau2.'),
        StructuredTool.from_function(
            func=list_collections,
            name='tau2_list_collections',
            description='Список коллекций доменной БД tau2.',
        ),
        StructuredTool.from_function(
            func=query_db,
            name='tau2_db_query',
            description='Прочитать коллекцию/записи доменной БД tau2 (пользователи, заказы, рейсы и т.п.).',
            args_schema=_Tau2QueryArgs,
        ),
        StructuredTool.from_function(
            func=documents_search,
            name='tau2_documents_search',
            description='Найти документы домена tau2 (например banking_knowledge).',
            args_schema=_Tau2DocArgs,
        ),
        StructuredTool.from_function(
            func=act,
            name='tau2_action',
            description='Выполнить доменное действие tau2 (например find_user_id_by_name_zip, create_task).',
            args_schema=_Tau2ActionArgs,
        ),
    )


def _normalize(value: Any) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return re.sub(r'\s+', ' ', str(value)).strip().lower()


def _args_match(actual: dict[str, Any], expected: dict[str, Any]) -> bool:
    return all(_normalize(actual.get(key)) == _normalize(value) for key, value in expected.items())


def evaluate_tau2(env: Tau2Environment, task: dict[str, Any], final_reply: str) -> dict[str, Any]:
    """Оценить задачу tau2 по actions/communicate_info и непустому ответу."""
    raw_criteria = task.get('evaluation_criteria')
    criteria = raw_criteria if isinstance(raw_criteria, dict) else {}
    raw_actions = criteria.get('actions')
    expected_actions = raw_actions if isinstance(raw_actions, list) else []
    communicate = criteria.get('communicate_info')
    communicate_items: list[Any] = []
    if isinstance(communicate, list):
        communicate_items = communicate
    elif communicate is not None:
        communicate_items = [communicate]
    breakdown: dict[str, float] = {}
    notes: list[str] = []
    matched_actions = 0
    reply_norm = _normalize(final_reply)
    for index, expected in enumerate(expected_actions):
        if not isinstance(expected, dict):
            continue
        name = str(expected.get('name') or '')
        raw_args = expected.get('arguments')
        args = raw_args if isinstance(raw_args, dict) else {}
        matched = any(
            item.get('name') == name
            and isinstance(item.get('arguments'), dict)
            and _args_match(item.get('arguments') or {}, args)
            for item in env.action_log
        )
        if not matched and expected.get('requestor') == 'user':
            values = [_normalize(value) for value in args.values() if isinstance(value, (str, int, float))]
            matched = bool(values) and all(value and value in reply_norm for value in values)
        breakdown[f'action:{name}:{index}'] = 1.0 if matched else 0.0
        matched_actions += 1 if matched else 0
    if expected_actions:
        breakdown['actions'] = matched_actions / len(expected_actions)
    matched_info = 0
    for index, item in enumerate(communicate_items):
        text = _normalize(item.get('value') if isinstance(item, dict) else item)
        ok = bool(text) and text in reply_norm
        breakdown[f'communicate:{index}'] = 1.0 if ok else 0.0
        matched_info += 1 if ok else 0
    if communicate_items:
        breakdown['communicate_info'] = matched_info / len(communicate_items)
    if not breakdown:
        breakdown['reply'] = 1.0 if final_reply.strip() else 0.0
        notes.append('локальная оценка: нет actions/communicate_info, проверен непустой ответ')
    score = sum(breakdown.values()) / len(breakdown)
    return {
        'score': round(max(0.0, min(1.0, score)), 4),
        'passed': score >= 1.0,
        'breakdown': breakdown,
        'notes': '; '.join(notes),
        'actions_expected': len(expected_actions),
        'actions_matched': matched_actions,
    }


def load_tau2_tasks(
    payload_dir: Path, domain: str, *, task_ids: list[str] | None = None, limit: int | None = None
) -> list[Tau2Task]:
    """Загрузить задачи домена tau2 из `data/tau2/domains/<domain>/tasks.json`."""
    domain_dir = payload_dir / 'data' / 'tau2' / 'domains' / domain
    tasks_path = domain_dir / 'tasks.json'
    if not tasks_path.is_file():
        raise FileNotFoundError(f'tau2: не найден tasks.json для домена {domain}')
    raw = json.loads(tasks_path.read_text(encoding='utf-8'))
    if not isinstance(raw, list):
        raise ValueError(f'tau2: tasks.json домена {domain} должен быть списком')
    tasks = [Tau2Task(domain=domain, task=item) for item in raw if isinstance(item, dict) and item.get('id')]
    if task_ids:
        wanted = set(task_ids)
        tasks = [item for item in tasks if item.task_id in wanted]
    if limit is not None and limit > 0:
        tasks = tasks[:limit]
    return tasks
