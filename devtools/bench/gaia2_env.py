# ruff: noqa: C901, D107, FURB110, PLR0911, PLR0912, PLR0915, PLR2004, RUF023, SIM102, TC003 - benchmark environment adapter
"""Локальная среда GAIA2: приложения-состояния, инструменты и оценка сценария.

Сценарии GAIA2 из parquet содержат `apps` (12 stateful-приложений) и `events`
(включая `OracleEvent` с ожидаемыми действиями/ответом). Этот модуль поднимает
in-process окружение поверх `app_state`, даёт агенту generic-инструменты
`gaia2_list_apps`/`gaia2_read_app`/`gaia2_act`/`gaia2_current_time` и
оценивает сценарий по совпадению действий и финального ответа с OracleEvent.

Это локальный адаптер для разработки и smoke-прогонов; официальные оценки
GAIA2 должны по-прежнему считаться официальным `gaia2-runner`/evaluator-ом.
"""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

__all__ = [
    'Gaia2Environment',
    'Gaia2Scenario',
    'build_gaia2_tools',
    'evaluate_gaia2',
    'extract_user_prompt',
    'load_gaia2_scenario_file',
    'load_gaia2_scenarios',
]

_TEXT_LIMIT = 12_000


def _truncate(value: Any, limit: int = _TEXT_LIMIT) -> Any:
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + '…'
    if isinstance(value, list):
        return value[:50]
    if isinstance(value, dict):
        return {str(key): value[key] for key in list(value)[:50]}
    return value


def _action_dict(event: dict[str, Any]) -> dict[str, Any]:
    raw_action = event.get('action')
    return raw_action if isinstance(raw_action, dict) else {}


def _action_args(event: dict[str, Any]) -> dict[str, Any]:
    action = _action_dict(event)
    raw_args = action.get('args')
    items = raw_args if isinstance(raw_args, list) else []
    result: dict[str, Any] = {}
    for item in items:
        if not isinstance(item, dict) or not item.get('name'):
            continue
        value = item.get('value')
        if isinstance(value, str):
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = value
            value = parsed
        result[str(item['name'])] = value
    return result


def extract_user_prompt(scenario: dict[str, Any]) -> str:
    """Вернуть первый пользовательский prompt из событий сценария."""
    for event in scenario.get('events', []) or []:
        if not isinstance(event, dict):
            continue
        action = _action_dict(event)
        if action.get('app') == 'AgentUserInterface' and action.get('function') == 'send_message_to_agent':
            content = _action_args(event).get('content')
            if isinstance(content, str) and content.strip():
                return content.strip()
    return ''


def load_gaia2_scenarios(
    payload_dir: Path,
    *,
    configs: list[str] | None = None,
    task_ids: list[str] | None = None,
    limit: int | None = None,
) -> list[Gaia2Scenario]:
    """Загрузить сценарии GAIA2 из parquet (требует pyarrow) или scenario-file."""
    scenario_file = payload_dir / 'scenario.json'
    if scenario_file.is_file():
        loaded_scenarios = load_gaia2_scenario_file(scenario_file)
        return _filter_scenarios(loaded_scenarios, task_ids=task_ids, limit=limit)
    try:
        import pyarrow.parquet as pq  # noqa: PLC0415 - опциональная зависимость benchmark-адаптера
    except ImportError as exc:  # pragma: no cover - зависит от окружения
        raise RuntimeError(
            'GAIA2 parquet требует pyarrow: установите его в окружение benchmark-а или '
            'передайте JSON через GAIA2_SCENARIO_FILE'
        ) from exc
    selected_configs = configs or ['adaptability', 'ambiguity', 'execution', 'search', 'time']
    scenarios: list[Gaia2Scenario] = []
    for config in selected_configs:
        matches = sorted((payload_dir / 'data').glob(f'{config}-test-*.parquet'))
        for path in matches:
            table = pq.read_table(path)
            for row in table.to_pylist():
                scenario = json.loads(row['scenario']) if isinstance(row.get('scenario'), str) else row.get('scenario')
                if not isinstance(scenario, dict):
                    continue
                scenario_id = str(
                    row.get('scenario_id')
                    or scenario.get('metadata', {}).get('definition', {}).get('scenario_id')
                    or ''
                )
                if not scenario_id:
                    continue
                scenarios.append(Gaia2Scenario(task_id=scenario_id, config=config, scenario=scenario))
    return _filter_scenarios(scenarios, task_ids=task_ids, limit=limit)


def load_gaia2_scenario_file(path: Path) -> list[Gaia2Scenario]:
    """Загрузить синтетический/выгруженный список сценариев из JSON."""
    raw = json.loads(path.read_text(encoding='utf-8'))
    items = raw.get('scenarios') if isinstance(raw, dict) else raw
    if not isinstance(items, list):
        raise ValueError('GAIA2 scenario file должен содержать список сценариев')
    scenarios: list[Gaia2Scenario] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_scenario = item.get('scenario')
        scenario = raw_scenario if isinstance(raw_scenario, dict) else item
        config = str(item.get('config') or item.get('category') or 'search')
        metadata = scenario.get('metadata')
        definition = metadata.get('definition') if isinstance(metadata, dict) else {}
        scenario_id = definition.get('scenario_id') if isinstance(definition, dict) else ''
        task_id = str(item.get('task_id') or scenario_id or '')
        if task_id:
            scenarios.append(Gaia2Scenario(task_id=task_id, config=config, scenario=scenario))
    return scenarios


class Gaia2Scenario:
    """Обёртка сценария с `task_id`, `config`, `prompt` и `scenario`."""

    __slots__ = ('task_id', 'config', 'scenario', 'prompt')

    def __init__(self, *, task_id: str, config: str, scenario: dict[str, Any]) -> None:
        self.task_id = task_id
        self.config = config
        self.scenario = scenario
        self.prompt = extract_user_prompt(scenario) or f'Выполни сценарий GAIA2 {task_id}.'


def _filter_scenarios(
    scenarios: list[Gaia2Scenario],
    *,
    task_ids: list[str] | None,
    limit: int | None,
) -> list[Gaia2Scenario]:
    if task_ids:
        wanted = set(task_ids)
        scenarios = [item for item in scenarios if item.task_id in wanted]
    if limit is not None and limit > 0:
        scenarios = scenarios[:limit]
    return scenarios


class Gaia2Environment:
    """In-process состояние 12 приложений одного GAIA2-сценария."""

    def __init__(self, scenario: dict[str, Any]) -> None:
        self._scenario = copy.deepcopy(scenario)
        self._apps: dict[str, dict[str, Any]] = {
            str(app.get('name')): app for app in self._scenario.get('apps', []) or [] if isinstance(app, dict)
        }
        definition = (self._scenario.get('metadata') or {}).get('definition') or {}
        self._now = float(definition.get('start_time') or 0.0)
        self._duration = float(definition.get('duration') or 0.0)
        self._files_extra: dict[str, str] = {}
        self.action_log: list[dict[str, Any]] = []

    @property
    def app_names(self) -> tuple[str, ...]:
        """Имена приложений сценария."""
        return tuple(self._apps)

    def _state(self, app: str) -> Any:
        return self._apps.get(app, {}).get('app_state')

    def current_time(self) -> dict[str, Any]:
        """Вернуть модельное время сценария."""
        return {
            'timestamp': self._now,
            'iso': datetime.fromtimestamp(self._now, tz=UTC).isoformat(),
            'duration_seconds': self._duration,
        }

    def list_apps(self) -> dict[str, Any]:
        """Вернуть список приложений и классы."""
        return {'apps': [{'name': name, 'class_name': app.get('class_name')} for name, app in self._apps.items()]}

    def _files_listing(self, path: str) -> list[str]:
        state = self._state('Files')
        root = state.get('files') if isinstance(state, dict) else {}
        results: list[str] = []

        def walk(node: dict[str, Any], prefix: str) -> None:
            name = str(node.get('name') or '')
            current = prefix if prefix else ''
            if node.get('type') == 'directory':
                child_prefix = f'{current.rstrip("/")}/{name}'.replace('//', '/') if name and name != '/' else current
                for child in node.get('children', []) or []:
                    if isinstance(child, dict):
                        walk(child, child_prefix or '/')
            else:
                results.append(f'{current.rstrip("/")}/{name}'.replace('//', '/'))

        if isinstance(root, dict):
            walk(root, '')
        results.extend(self._files_extra)
        normalized = path.strip()
        if normalized and normalized != '/':
            results = [item for item in results if normalized.rstrip('/') in item]
        return sorted(set(results))

    def read_app(self, app: str, *, query: str = '', limit: int = 20) -> dict[str, Any]:
        """Прочитать/отфильтровать состояние приложения."""
        if app not in self._apps:
            raise ValueError(f'неизвестное приложение GAIA2: {app}; доступны: {", ".join(self._apps)}')
        max_items = max(1, min(int(limit), 50))
        needle = query.strip().lower()
        if app == 'AgentUserInterface':
            messages = self._state(app).get('messages', []) if isinstance(self._state(app), dict) else []
            return {'app': app, 'messages': _truncate(list(messages)[-max_items:])}
        if app == 'Files':
            paths = self._files_listing(query)
            return {'app': app, 'files': paths[:max_items]}
        if app in {'Contacts', 'InternalContacts'}:
            state = self._state(app)
            contacts = state.get('contacts', {}) if isinstance(state, dict) else {}
            rows = []
            for contact in contacts.values() if isinstance(contacts, dict) else []:
                if not isinstance(contact, dict):
                    continue
                text = json.dumps(contact, ensure_ascii=False).lower()
                if not needle or needle in text:
                    rows.append(contact)
            return {'app': app, 'contacts': _truncate(rows[:max_items])}
        if app == 'Emails':
            state = self._state(app)
            folders = state.get('folders', {}) if isinstance(state, dict) else {}
            rows = []
            for folder_name, folder in folders.items() if isinstance(folders, dict) else []:
                emails = folder.get('emails', []) if isinstance(folder, dict) else []
                for message in emails if isinstance(emails, list) else []:
                    if not isinstance(message, dict):
                        continue
                    item = {**message, 'folder': folder_name}
                    if not needle or needle in json.dumps(item, ensure_ascii=False).lower():
                        rows.append(item)
            return {'app': app, 'emails': _truncate(rows[:max_items])}
        if app in {'Messages', 'Chats'}:
            state = self._state(app)
            conversations = state.get('conversations', {}) if isinstance(state, dict) else {}
            rows = []
            for conv_id, conversation in conversations.items() if isinstance(conversations, dict) else []:
                if not isinstance(conversation, dict):
                    continue
                item = {'conversation_id': conv_id, **conversation}
                if not needle or needle in json.dumps(item, ensure_ascii=False).lower():
                    rows.append(item)
            return {'app': app, 'conversations': _truncate(rows[:max_items])}
        if app == 'Calendar':
            state = self._state(app)
            events = state.get('events', {}) if isinstance(state, dict) else {}
            rows = [
                item
                for item in (events.values() if isinstance(events, dict) else events)
                if isinstance(item, dict) and (not needle or needle in json.dumps(item, ensure_ascii=False).lower())
            ]
            return {'app': app, 'events': _truncate(rows[:max_items])}
        if app == 'RentAFlat':
            state = self._state(app)
            apartments = state.get('apartments', {}) if isinstance(state, dict) else {}
            rows = [
                item
                for item in (apartments.values() if isinstance(apartments, dict) else apartments)
                if isinstance(item, dict) and (not needle or needle in json.dumps(item, ensure_ascii=False).lower())
            ]
            return {'app': app, 'apartments': _truncate(rows[:max_items])}
        if app == 'Shopping':
            state = self._state(app)
            products = state.get('products', {}) if isinstance(state, dict) else {}
            rows = [
                item
                for item in (products.values() if isinstance(products, dict) else products)
                if isinstance(item, dict) and (not needle or needle in json.dumps(item, ensure_ascii=False).lower())
            ]
            return {'app': app, 'products': _truncate(rows[:max_items])}
        if app == 'Cabs':
            state = self._state(app)
            return {'app': app, 'data': _truncate(state)}
        if app == 'City':
            state = self._state(app)
            if needle and isinstance(state, dict):
                matched = {
                    key: value
                    for key, value in state.items()
                    if needle in str(key).lower() or needle in json.dumps(value, ensure_ascii=False).lower()
                }
                return {'app': app, 'data': _truncate(matched or state)}
            return {'app': app, 'data': _truncate(state)}
        return {'app': app, 'data': _truncate(self._state(app))}

    def act(self, app: str, action: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Записать действие агента и по возможности изменить состояние приложения."""
        if app not in self._apps:
            raise ValueError(f'неизвестное приложение GAIA2: {app}; доступны: {", ".join(self._apps)}')
        args = dict(arguments or {})
        normalized_action = action.strip()
        if not normalized_action:
            raise ValueError('пустое действие GAIA2')
        self.action_log.append({'app': app, 'action': normalized_action, 'arguments': args})
        mutated = False
        state = self._state(app)
        if app == 'AgentUserInterface' and normalized_action == 'send_message_to_user':
            content = str(args.get('content') or '')
            if isinstance(state, dict):
                state.setdefault('messages', []).append({'role': 'assistant', 'content': content})
                mutated = True
        elif app == 'Files' and normalized_action in {'write_file', 'create_file', 'save_file'}:
            path = str(args.get('path') or args.get('file_path') or '').strip()
            if path:
                self._files_extra[path] = str(args.get('content') or '')
                mutated = True
        elif app == 'Files' and normalized_action == 'delete_file':
            path = str(args.get('path') or args.get('file_path') or '').strip()
            if path in self._files_extra:
                self._files_extra.pop(path, None)
                mutated = True
        elif app == 'Emails' and normalized_action in {'send_email', 'create_draft'}:
            if isinstance(state, dict):
                folders = state.setdefault('folders', {})
                folder_name = 'DRAFTS' if normalized_action == 'create_draft' else 'SENT'
                folder = folders.setdefault(folder_name, {'emails': []})
                folder.setdefault('emails', []).append(args)
                mutated = True
        elif app in {'Messages', 'Chats'} and normalized_action in {'send_message', 'create_and_add_message'}:
            if isinstance(state, dict):
                conversations = state.setdefault('conversations', {})
                conv_id = str(args.get('conversation_id') or args.get('user_id') or 'new')
                conversation = conversations.setdefault(conv_id, {'participant_ids': [conv_id], 'messages': []})
                conversation.setdefault('messages', []).append({'content': args.get('content', ''), 'sender': 'agent'})
                mutated = True
        elif app == 'Calendar' and normalized_action in {'add_calendar_event', 'create_event', 'add_event'}:
            if isinstance(state, dict):
                events = state.setdefault('events', {})
                event_id = f'agent_event_{len(events) + 1}'
                if isinstance(events, dict):
                    events[event_id] = args
                else:
                    events.append(args)
                mutated = True
        elif app == 'Shopping' and normalized_action in {'add_to_cart', 'checkout', 'place_order'}:
            if isinstance(state, dict):
                state.setdefault('agent_actions', []).append({'action': normalized_action, 'arguments': args})
                mutated = True
        elif app == 'Cabs' and normalized_action in {'book_cab', 'create_ride'}:
            if isinstance(state, dict):
                state.setdefault('ride_history', []).append({'status': 'BOOKED', **args})
                mutated = True
        return {'recorded': True, 'mutated': mutated, 'app': app, 'action': normalized_action}


class _Gaia2ReadArgs(BaseModel):
    app: str = Field(min_length=1, description='Имя приложения GAIA2 (например Emails, Contacts, Files).')
    query: str = Field(default='', max_length=300, description='Строка фильтра без учёта регистра.')
    limit: int = Field(default=20, ge=1, le=50)


class _Gaia2ActArgs(BaseModel):
    app: str = Field(min_length=1, description='Имя приложения GAIA2.')
    action: str = Field(min_length=1, max_length=120, description='Имя функции/действия приложения.')
    arguments: dict[str, Any] = Field(default_factory=dict, description='Аргументы действия.')


def build_gaia2_tools(env: Gaia2Environment) -> tuple[Any, ...]:
    """Собрать generic-инструменты для всех приложений сценария GAIA2."""
    from langchain_core.tools import StructuredTool  # noqa: PLC0415 - тяжёлый импорт только при сборке tools

    def list_apps() -> dict[str, Any]:
        """Перечислить приложения сценария GAIA2."""
        return {'status': 'ok', **env.list_apps()}

    def read_app(app: str, query: str = '', limit: int = 20) -> dict[str, Any]:
        """Прочитать/отфильтровать данные приложения GAIA2."""
        try:
            return {'status': 'ok', 'data': env.read_app(app, query=query, limit=limit)}
        except ValueError as exc:
            return {'status': 'error', 'error_code': 'invalid_argument', 'message': str(exc)}

    def act(app: str, action: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        """Выполнить действие в приложении GAIA2 и записать его в журнал."""
        try:
            return {'status': 'ok', 'data': env.act(app, action, arguments or {})}
        except ValueError as exc:
            return {'status': 'error', 'error_code': 'invalid_argument', 'message': str(exc)}

    def current_time() -> dict[str, Any]:
        """Вернуть модельное время сценария."""
        return {'status': 'ok', 'data': env.current_time()}

    return (
        StructuredTool.from_function(
            func=list_apps, name='gaia2_list_apps', description='Перечислить приложения GAIA2.'
        ),
        StructuredTool.from_function(
            func=read_app,
            name='gaia2_read_app',
            description='Прочитать данные приложения GAIA2 (Contacts, Emails, Messages, Chats, Calendar, Files, Shopping и др.).',
            args_schema=_Gaia2ReadArgs,
        ),
        StructuredTool.from_function(
            func=act,
            name='gaia2_act',
            description='Выполнить действие в приложении GAIA2 (send_message_to_user, send_email, add_calendar_event, write_file и др.).',
            args_schema=_Gaia2ActArgs,
        ),
        StructuredTool.from_function(
            func=current_time, name='gaia2_current_time', description='Модельное время сценария.'
        ),
    )


def _normalize(value: Any) -> str:
    if isinstance(value, (dict, list)):
        value = json.dumps(value, ensure_ascii=False, sort_keys=True)
    return re.sub(r'\s+', ' ', str(value)).strip().lower()


def _answer_matches(expected: str, actual: str) -> bool:
    exp = _normalize(expected)
    act = _normalize(actual)
    if not exp or not act:
        return False
    if exp in act or act == exp:
        return True
    exp_numbers = re.findall(r'-?\d+(?:\.\d+)?', exp)
    if exp_numbers and all(number in act for number in exp_numbers):
        return True
    exp_words = {word for word in re.findall(r'[a-zа-я0-9]+', exp) if len(word) > 2}
    act_words = {word for word in re.findall(r'[a-zа-я0-9]+', act) if len(word) > 2}
    return bool(exp_words) and len(exp_words & act_words) / len(exp_words) >= 0.7


def evaluate_gaia2(env: Gaia2Environment, scenario: dict[str, Any], final_reply: str) -> dict[str, Any]:
    """Оценить сценарий по OracleEvent: ответ пользователю и ожидаемые действия."""
    expected_actions: list[dict[str, Any]] = []
    expected_answer = ''
    for event in scenario.get('events', []) or []:
        if not isinstance(event, dict) or event.get('class_name') != 'OracleEvent':
            continue
        action = _action_dict(event)
        app = str(action.get('app') or '')
        function = str(action.get('function') or '')
        if not app or not function:
            continue
        if app == 'AgentUserInterface' and function == 'send_message_to_user':
            expected_answer = str(_action_args(event).get('content') or expected_answer)
            continue
        expected_actions.append({'app': app, 'action': function, 'arguments': _action_args(event)})
    breakdown: dict[str, float] = {}
    notes: list[str] = []
    if expected_answer:
        matched = _answer_matches(expected_answer, final_reply)
        breakdown['answer'] = 1.0 if matched else 0.0
        if not matched:
            notes.append('финальный ответ не совпал с OracleEvent')
    matched_actions = 0
    for action_index, expected in enumerate(expected_actions):
        candidates = [
            item for item in env.action_log if item['app'] == expected['app'] and item['action'] == expected['action']
        ]
        ok = False
        for candidate in candidates:
            actual_args = candidate.get('arguments') or {}
            if all(
                _normalize(actual_args.get(key)) == _normalize(value)
                for key, value in (expected['arguments'] or {}).items()
            ):
                ok = True
                break
        matched_actions += 1 if ok else 0
        breakdown[f'action:{expected["app"]}.{expected["action"]}:{action_index}'] = 1.0 if ok else 0.0
    if expected_actions:
        breakdown['actions'] = matched_actions / len(expected_actions)
    if not breakdown:
        breakdown['reply'] = 1.0 if final_reply.strip() else 0.0
        notes.append('в сценарии нет OracleEvent: оценён только непустой ответ')
    score = sum(breakdown.values()) / len(breakdown)
    return {
        'score': round(max(0.0, min(1.0, score)), 4),
        'passed': score >= 1.0,
        'breakdown': breakdown,
        'notes': '; '.join(notes),
        'expected_answer': expected_answer,
        'actions_expected': len(expected_actions),
        'actions_matched': matched_actions,
    }
